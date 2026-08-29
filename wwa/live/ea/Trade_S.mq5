//+------------------------------------------------------------------+
//|                                             TradeSyncSlave.mq5   |
//|                              Trade Sync Engine - Slave EA        |
//|            Receives trades & orders from the API and executes     |
//+------------------------------------------------------------------+
#property copyright "Trade Sync Engine"
#property version   "2.00"
#property strict

//--- Input Parameters - Connection
//    This EA and the API share a VPS, so the address is the loopback one. It is
//    not reachable from anywhere else and needs no credential -- see AuthHeader.
input string   API_URL              = "http://127.0.0.1:8080";     // API Base URL
input string   SLAVE_ID             = "Slave_01";                  // Dashboard ID
input int      POLL_INTERVAL_MS     = 500;                         // Polling interval (ms)

//--- Input Parameters - Sizing
//    Lots come from the risk percent the server sends with each trade -- a
//    property of the prop account, set with `fleetctl.py account risk`, default
//    1% -- applied to THIS account's balance over the master's stop distance.
//
//    **The master's own lot size is not used and cannot be.** The master is a
//    signal source, most likely a demo, and what it risks per trade says
//    nothing about what a $100K evaluation should risk. The EA used to scale by
//    SLAVE_ACCOUNT_SIZE / MASTER_ACCOUNT_SIZE whenever risk sizing was
//    unavailable, which quietly turned an arbitrary demo volume into a real
//    position on a funded account.
//
//    A trade with no stop has no distance to size from, so there is nothing to
//    compute. NO_STOP_LOTS is what to do about that: 0 skips the trade, which
//    is the safe answer on an account with a drawdown limit. Set a small fixed
//    volume only if the trader habitually opens first and attaches the stop
//    afterwards -- and note the risk on it is unbounded until they do.
input double   NO_STOP_LOTS         = 0.0;     // Lots when a trade has no SL (0 = skip it)

//--- Input Parameters - Volume Variance
input double   LOT_VARIANCE_PCT     = 3.0;     // Lot size variance (+/- %)

//--- Input Parameters - Time Delay Variance  
input int      MIN_DELAY_MS         = 1000;    // Minimum entry delay (ms)
input int      MAX_DELAY_MS         = 4000;    // Maximum entry delay (ms)

//--- Input Parameters - SL/TP Variance
input double   SL_VARIANCE_PIPS     = 2.0;     // SL variance (+/- pips)
input double   TP_VARIANCE_PIPS     = 2.0;     // TP variance (+/- pips)

//--- Input Parameters - Pending Order Price Variance
input double   PRICE_VARIANCE_PIPS  = 1.5;     // Pending order price variance (+/- pips)

//--- Input Parameters - Magic Number
input int      MAGIC_NUMBER         = 0;       // Magic Number (0 = looks manual)

//--- Input Parameters - Max Slippage
input int      MAX_SLIPPAGE         = 30;      // Max slippage (points)

//--- Structures for position mapping
struct TradeMapping
{
   long   master_ticket;
   ulong  slave_ticket;
   double master_sl;
   double master_tp;
   // What the master traded when we opened, and what we opened. A partial
   // close is detected from the RATIO of these two, never by re-running the
   // sizing function: sizing applies random jitter, so calling it twice gives
   // two answers and the difference reads as a partial close that never
   // happened. Under risk sizing it would be worse still -- the balance moves
   // between polls, so every poll would compute a different target.
   double master_lots;
   double intended_lots;
   // Consecutive polls in which the master ticket was in NEITHER the active
   // list nor the pending list. One miss is not a close -- see
   // CheckForClosedTrades.
   int    missing_polls;
};

struct PendingTrade
{
   long     master_ticket;
   string   symbol;
   int      order_type;
   double   lot_size;
   double   risk_pct;
   double   open_price;
   double   sl;
   double   tp;
   datetime execute_at;
};

//--- Structures for pending order mapping
struct OrderMapping
{
   long   master_ticket;
   ulong  slave_ticket;       // Slave's pending order ticket
   double master_price;       // The stop that ARMS it (all pending types)
   // A STOP LIMIT has a second price: the limit placed once the stop is
   // touched. 0 for every other type. It is the ENTRY, so it is what risk is
   // sized from -- see ExecutePendingOrder.
   double master_stoplimit;
   double master_sl;
   double master_tp;
   // Carried so a triggered pending order hands a complete mapping to
   // g_mappings -- otherwise a partial close after the trigger is undetectable.
   double master_lots;
   double intended_lots;
};

struct PendingOrderQueue
{
   long     master_ticket;
   string   symbol;
   int      order_type;
   double   lot_size;
   double   risk_pct;
   double   price;
   double   stoplimit;        // STOP LIMIT only; 0 otherwise. The entry price.
   double   sl;
   double   tp;
   datetime execute_at;
};

//--- Global Variables
TradeMapping       g_mappings[];           // Position: Master -> Slave mapping
PendingTrade       g_pending[];            // Market trades waiting for delay
OrderMapping       g_order_mappings[];     // Pending orders: Master -> Slave mapping
PendingOrderQueue  g_pending_orders[];     // Pending orders waiting for delay
bool               g_initialized = false;
long               g_failed_orders[];  // Track failed order refs to avoid infinite retry
long               g_api_active_tickets[]; // Current master tickets from API (Active)

//--- THE MASTER'S PENDING ORDERS, and they are why this array exists.
//    A master ticket that is still a pending ORDER is absent from
//    /trades/active for a reason that has nothing to do with closing, and
//    CheckForClosedTrades used to read that absence as "the master closed it".
//    See the comment on CheckForClosedTrades for what that cost.
long               g_api_pending_tickets[];

//--- Did each list actually answer THIS tick? A failed poll must never be
//    mistaken for an empty one: "no active trades" is the instruction to
//    flatten the fleet, so inferring it from a timeout would close every
//    position the fleet holds.
bool               g_active_answered  = false;
bool               g_pending_answered = false;

//--- The combined poll. See FetchFleetPoll for why it exists; these live up
//    here because OnTimer reads g_poll_state and MQL5 wants a global declared
//    before the line that uses it.
#define POLL_SEPARATE       0   // ask the two old endpoints, as before
#define POLL_COMBINED       1   // one answer, already split, use it
#define POLL_ANSWERED_EMPTY 2   // it answered and the answer was "no" -- do
                                // NOT then ask the same thing twice more

int                g_poll_state  = POLL_SEPARATE;
string             g_poll_trades = "";
string             g_poll_orders = "";
bool               g_poll_absent = false;  // latched: no /slaves/poll here

//+------------------------------------------------------------------+
//| Recover mapped trades from Global Variables after a restart         |
//+------------------------------------------------------------------+
void RecoverStateFromGlobals()
{
   int total = GlobalVariablesTotal();
   for(int i = total - 1; i >= 0; i--)
   {
      string name = GlobalVariableName(i);
      if(StringFind(name, "TS_P_") == 0)
      {
         long master_ticket = StringToInteger(StringSubstr(name, 5));
         ulong slave_ticket = (ulong)GlobalVariableGet(name);
         
         if(PositionSelectByTicket(slave_ticket))
         {
            int size = ArraySize(g_mappings);
            ArrayResize(g_mappings, size + 1);
            g_mappings[size].master_ticket = master_ticket;
            g_mappings[size].slave_ticket  = slave_ticket;
            g_mappings[size].master_sl     = PositionGetDouble(POSITION_SL);
            g_mappings[size].master_tp     = PositionGetDouble(POSITION_TP);
            // The sizing baseline did not survive the restart. Zero means "no
            // baseline", which suppresses partial-close inference on this
            // position -- correct: a guess here trims a live trade.
            g_mappings[size].master_lots   = 0.0;
            g_mappings[size].intended_lots = PositionGetDouble(POSITION_VOLUME);
            g_mappings[size].missing_polls = 0;
            Print("[S] recovered pos linked ", PositionGetString(POSITION_SYMBOL));
         }
         else
         {
            GlobalVariableDel(name);
         }
      }
      else if(StringFind(name, "TS_O_") == 0)
      {
         long master_ticket = StringToInteger(StringSubstr(name, 5));
         ulong slave_ticket = (ulong)GlobalVariableGet(name);
         
         if(OrderSelect(slave_ticket))
         {
            int size = ArraySize(g_order_mappings);
            ArrayResize(g_order_mappings, size + 1);
            g_order_mappings[size].master_ticket = master_ticket;
            g_order_mappings[size].slave_ticket  = slave_ticket;
            g_order_mappings[size].master_price  = OrderGetDouble(ORDER_PRICE_OPEN);
            // Recovered from OUR OWN order, so a stop limit that survived a
            // restart is not seen as "the master moved the limit" on the next
            // poll and needlessly modified.
            g_order_mappings[size].master_stoplimit = OrderGetDouble(ORDER_PRICE_STOPLIMIT);
            g_order_mappings[size].master_sl     = OrderGetDouble(ORDER_SL);
            g_order_mappings[size].master_tp     = OrderGetDouble(ORDER_TP);
            // No baseline survived the restart -- see the position path above.
            g_order_mappings[size].master_lots   = 0.0;
            g_order_mappings[size].intended_lots = OrderGetDouble(ORDER_VOLUME_CURRENT);
            Print("[S] recovered pnd linked ", OrderGetString(ORDER_SYMBOL));
         }
         else
         {
            GlobalVariableDel(name);
         }
      }
   }
}

//+------------------------------------------------------------------+
//| Recover mapped trades from Backend Database                         |
//+------------------------------------------------------------------+
void RecoverStateFromBackend()
{
   string url = API_URL + "/slaves/recovery/" + SLAVE_ID;
   string response = SendHTTPGet(url);
   
   if(response == "" || response == "[]") return;
   
   int pos = 0;
   while(true)
   {
      int obj_start = StringFind(response, "{", pos);
      if(obj_start == -1) break;
      
      int obj_end = StringFind(response, "}", obj_start);
      if(obj_end == -1) break;
      
      string obj = StringSubstr(response, obj_start, obj_end - obj_start + 1);
      
      long  master_ticket = (long)ExtractJSONNumber(obj, "master_ticket");
      ulong slave_ticket  = (ulong)ExtractJSONNumber(obj, "slave_ticket");
      
      if(master_ticket > 0 && slave_ticket > 0)
      {
         if(PositionSelectByTicket(slave_ticket))
         {
            int size = ArraySize(g_mappings);
            ArrayResize(g_mappings, size + 1);
            g_mappings[size].master_ticket = master_ticket;
            g_mappings[size].slave_ticket  = slave_ticket;
            g_mappings[size].master_sl     = PositionGetDouble(POSITION_SL);
            g_mappings[size].master_tp     = PositionGetDouble(POSITION_TP);
            g_mappings[size].master_lots   = 0.0;
            g_mappings[size].intended_lots = PositionGetDouble(POSITION_VOLUME);
            g_mappings[size].missing_polls = 0;
            LinkPosition(master_ticket, slave_ticket);
            Print("[S] DB rec pos: ", PositionGetString(POSITION_SYMBOL));
         }
         else if(OrderSelect(slave_ticket))
         {
            int size = ArraySize(g_order_mappings);
            ArrayResize(g_order_mappings, size + 1);
            g_order_mappings[size].master_ticket = master_ticket;
            g_order_mappings[size].slave_ticket  = slave_ticket;
            g_order_mappings[size].master_price  = OrderGetDouble(ORDER_PRICE_OPEN);
            // Recovered from OUR OWN order, so a stop limit that survived a
            // restart is not seen as "the master moved the limit" on the next
            // poll and needlessly modified.
            g_order_mappings[size].master_stoplimit = OrderGetDouble(ORDER_PRICE_STOPLIMIT);
            g_order_mappings[size].master_sl     = OrderGetDouble(ORDER_SL);
            g_order_mappings[size].master_tp     = OrderGetDouble(ORDER_TP);
            // No baseline survived the restart -- see the position path above.
            g_order_mappings[size].master_lots   = 0.0;
            g_order_mappings[size].intended_lots = OrderGetDouble(ORDER_VOLUME_CURRENT);
            GlobalVariableSet("TS_O_" + IntegerToString(master_ticket), (double)slave_ticket);
            Print("[S] DB rec pnd: ", OrderGetString(ORDER_SYMBOL));
         }
      }
      
      pos = obj_end + 1;
   }
}

//+------------------------------------------------------------------+
//| Expert initialization function                                     |
//+------------------------------------------------------------------+
// ONE TERMINAL, ONE SLAVE. The node id IS this terminal's identity: the server
// routes `/trades/active` by it, `mark_delivered` stamps it, and every execution
// is filed under it. Two copies of this EA on two charts of the same terminal are
// therefore ONE node doing everything twice -- and they do not merely duplicate,
// they fight.
//
// Measured on the demo terminal, 2026-08-18: `Trade_S (XAUUSD,M1)` attached at
// 23:08 and `Trade_S (EURUSD,M1)` at 23:44, both polling the same node id. On the
// next signal both queued the trade; one opened 23.92 lots and the other's
// duplicate-guard adopted the position ("heuristic linked pos"), which is the
// only reason there was not a double entry. Then one mirrored the master's 50%
// partial while the other reported that partial as a finished trade, and at the
// close one closed the position while the other got `ERR: close e:4756` closing
// what was already gone. The record ended up with the remnant's volume (11.96 of
// 23.92) and a P&L inferred from a stale float (-$83.72 against a realised
// -$95.68).
//
// Worse, the two instances need not even be the same BUILD: an .ex5 replaced on
// disk while one instance is attached leaves that instance running the old code
// and the next attach loading the new one. That is exactly what happened -- the
// stale instance was the one that reported a partial as a close.
//
// The lock is a terminal-global holding the owning chart id, and it is released
// only by its owner. `ChartSymbol` returns "" for a chart that no longer exists,
// which is what stops a crashed instance locking the terminal out for good.
#define SLAVE_INSTANCE_LOCK "TS_SLAVE_INSTANCE"

bool ClaimSingleInstance()
{
   if(GlobalVariableCheck(SLAVE_INSTANCE_LOCK))
   {
      long owner = (long)GlobalVariableGet(SLAVE_INSTANCE_LOCK);
      if(owner != ChartID() && ChartSymbol(owner) != "")
      {
         Print("[S] REFUSING TO START. Trade_S is already running on chart ",
               owner, " (", ChartSymbol(owner), "). One terminal is ONE node: a",
               " second copy polls the same node id, mirrors the same trades and",
               " fights the first one over closing them. Remove this one, or the",
               " other.");
         return false;
      }
   }
   GlobalVariableSet(SLAVE_INSTANCE_LOCK, (double)ChartID());
   return true;
}

int OnInit()
{
   if(!ClaimSingleInstance()) return(INIT_FAILED);

   MathSrand(GetTickCount());
   RecoverStateFromGlobals();
   
   if(ArraySize(g_mappings) == 0 && ArraySize(g_order_mappings) == 0)
   {
      RecoverStateFromBackend();
   }
   
   EventSetMillisecondTimer(POLL_INTERVAL_MS);

   Print("[S] Ready. Endpoint: ", API_URL);
   ReportTradePermission(true);
   Print("[S] Sizing: risk %/trade from the server",
         (NO_STOP_LOTS > 0.0
            ? " | no-SL: " + DoubleToString(NO_STOP_LOTS, 2) + " lots"
            : " | no-SL: skip"),
         " | D: ", MIN_DELAY_MS, "-", MAX_DELAY_MS, "ms",
         " | LV: +/-", LOT_VARIANCE_PCT, "%",
         " | SV: +/-", SL_VARIANCE_PIPS, "p",
         " | TV: +/-", TP_VARIANCE_PIPS, "p",
         " | PV: +/-", PRICE_VARIANCE_PIPS, "p");
   
   g_initialized = true;
   return(INIT_SUCCEEDED);
}

//+------------------------------------------------------------------+
//| Get the correct filling mode for the symbol                         |
//+------------------------------------------------------------------+
ENUM_ORDER_TYPE_FILLING GetFillingMode(string symbol)
{
   int filling = (int)SymbolInfoInteger(symbol, SYMBOL_FILLING_MODE);

   if((filling & SYMBOL_FILLING_FOK) != 0) return ORDER_FILLING_FOK;
   if((filling & SYMBOL_FILLING_IOC) != 0) return ORDER_FILLING_IOC;

   return ORDER_FILLING_RETURN;
}

//+------------------------------------------------------------------+
//| NEVER CONCLUDE "NO ORDER" FROM A FAILED SEND                       |
//+------------------------------------------------------------------+
// MetaTrader build 6116 returns FALSE from `OrderSend` for a pending order the
// server has ACCEPTED AND PLACED, and it leaves the result structure empty --
// retcode 0, order 0 -- so there is nothing in the reply to tell you otherwise.
// The terminal's own journal says both things on consecutive lines:
//
//   order #287452399 sell limit 2.66 / 2.66 XAUUSD at 4651.35 done in 50.571 ms
//   failed sell limit 2.66 XAUUSD at 4651.35 sl: 4654.88 tp: 4616.52 [Done]
//
// Measured on the live fleet, 2026-08-26, on FTMO *and* on the MetaQuotes demo
// the master runs on -- so it is the terminal, not a broker. Build 6106 did not
// do it; the terminals were updated on 16 August. Three orders across two
// accounts were placed, filled, and run to their stop while this EA believed
// none of them existed: no mapping, therefore no modify, no close with the
// master, and the server was told nothing had opened. -$3,141 across two
// evaluations, with the fleet reading "routed, but nothing opened" throughout.
// The positions survived only because their stop loss was attached at placement
// and lives on the broker's server.
//
// So the reply is no longer the only witness. When a send cannot account for
// itself, ask the TERMINAL what exists and adopt it. The filters are magic +
// symbol + type + volume + price + "placed since we sent" + "not already
// mapped", which between them cannot match an order this EA is already
// managing, and the newest match wins.

//+------------------------------------------------------------------+
//| "READY" MUST NOT MEAN "READY EXCEPT IT CANNOT TRADE"              |
//+------------------------------------------------------------------+
// MT5 turns AutoTrading OFF by itself whenever the logged-in account changes,
// and a restart onto a new prop account does exactly that:
//
//   Experts  automated trading is disabled because the account has been changed
//   Trade_S  [S] Ready. Endpoint: http://127.0.0.1:8080
//
// Measured on this fleet 2026-08-26: three of five terminals sat in that state
// after being restarted. Nothing in this EA checked, so each one registered,
// synced, reported its balance and answered every poll -- online, bound, seated
// on the dashboard -- while being physically unable to place an order. That is
// the worst shape a copier failure can take, and it is the one this file keeps
// finding: perfectly healthy, copying nothing.
//
// Checked on start and on every poll. `g_trade_blocked` makes the transition
// the loud event rather than repeating a line 120 times a minute -- but the
// FIRST report always prints, so a terminal that comes up blocked says so.
bool g_trade_blocked = false;

void ReportTradePermission(bool first)
{
   // Two different switches and they fail separately: the terminal's own
   // AutoTrading button, and "Allow Algo Trading" in this EA's properties.
   bool terminal_ok = (bool)TerminalInfoInteger(TERMINAL_TRADE_ALLOWED);
   bool expert_ok   = (bool)MQLInfoInteger(MQL_TRADE_ALLOWED);
   bool blocked     = !(terminal_ok && expert_ok);

   if(!blocked)
   {
      if(g_trade_blocked)
         Print("[S] TRADING RE-ENABLED -- this terminal can place orders again.");
      else if(first)
         Print("[S] Trading permitted (terminal + expert).");
      g_trade_blocked = false;
      return;
   }

   if(!g_trade_blocked || first)
   {
      string why = !terminal_ok
         ? "the terminal's AutoTrading button is OFF"
         : "this EA's 'Allow Algo Trading' property is OFF";
      Print("[S] *** NOT TRADING: ", why, ". ***");
      Print("[S] *** The fleet will look online and copy NOTHING. MT5 disables "
            "AutoTrading by itself when the account changes unless "
            "[Experts] Account=0 is set in the terminal's startup config. ***");
      // Deliberately NOT Alert(): these terminals run headless on a VPS, so a
      // modal nobody is there to dismiss is one more window in front of the
      // charts and, worse, it swallows the keystrokes any repair would send.
      // The log is the surface here.
   }
   g_trade_blocked = true;
}

bool IsSlaveTicketKnown(ulong ticket)
{
   for(int i = 0; i < ArraySize(g_order_mappings); i++)
      if(g_order_mappings[i].slave_ticket == ticket) return true;
   for(int i = 0; i < ArraySize(g_mappings); i++)
      if(g_mappings[i].slave_ticket == ticket) return true;
   return false;
}

// A working order we just asked for. Returns 0 when there is genuinely none.
ulong RecoverPlacedOrder(const string symbol, ENUM_ORDER_TYPE type,
                         double volume, double price, datetime since)
{
   double tolerance = SymbolInfoDouble(symbol, SYMBOL_POINT) * 100;
   for(int i = OrdersTotal() - 1; i >= 0; i--)
   {
      ulong ticket = OrderGetTicket(i);
      if(ticket == 0) continue;
      if(OrderGetInteger(ORDER_MAGIC) != MAGIC_NUMBER) continue;
      if(OrderGetString(ORDER_SYMBOL) != symbol) continue;
      if((ENUM_ORDER_TYPE)OrderGetInteger(ORDER_TYPE) != type) continue;
      if((datetime)OrderGetInteger(ORDER_TIME_SETUP) < since) continue;
      if(MathAbs(OrderGetDouble(ORDER_VOLUME_CURRENT) - volume) > 0.00001) continue;
      if(MathAbs(OrderGetDouble(ORDER_PRICE_OPEN) - price) > tolerance) continue;
      if(IsSlaveTicketKnown(ticket)) continue;
      return ticket;
   }
   return 0;
}

// The same question for a market entry -- and for a pending order that filled
// between the send and this check, since in MT5 the position inherits the
// order's ticket.
ulong RecoverOpenedPosition(const string symbol, bool is_buy,
                            double volume, datetime since)
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if(PositionGetInteger(POSITION_MAGIC) != MAGIC_NUMBER) continue;
      if(PositionGetString(POSITION_SYMBOL) != symbol) continue;
      long want = is_buy ? POSITION_TYPE_BUY : POSITION_TYPE_SELL;
      if(PositionGetInteger(POSITION_TYPE) != want) continue;
      if((datetime)PositionGetInteger(POSITION_TIME) < since) continue;
      if(MathAbs(PositionGetDouble(POSITION_VOLUME) - volume) > 0.00001) continue;
      if(IsSlaveTicketKnown(ticket)) continue;
      return ticket;
   }
   return 0;
}

//+------------------------------------------------------------------+
//| Expert deinitialization function                                    |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   EventKillTimer();
   // Only the owner releases the lock. A refused second instance deinitialises
   // too, and must not hand the terminal back on its way out.
   if(GlobalVariableCheck(SLAVE_INSTANCE_LOCK)
      && (long)GlobalVariableGet(SLAVE_INSTANCE_LOCK) == ChartID())
      GlobalVariableDel(SLAVE_INSTANCE_LOCK);
   Print("[S] Stopped. Code: ", reason);
}

//+------------------------------------------------------------------+
//| Timer function - main polling loop                                  |
//+------------------------------------------------------------------+
void OnTimer()
{
   if(!g_initialized) return;
   
   static int tick_counter = 0;
   static int close_report_counter = 0;
   tick_counter++;
   close_report_counter++;

   // Cheap -- two terminal properties, no I/O -- and it has to be here rather
   // than only at start: MT5 can revoke AutoTrading mid-session (an account
   // change, or somebody pressing the button), and the poll is the only place
   // that would ever notice.
   ReportTradePermission(false);

   g_active_answered  = false;
   g_pending_answered = false;

   // 1. Process delayed market trades
   ProcessPendingTrades();
   
   // 2. Process delayed pending orders
   ProcessPendingOrderQueue();
   
   // 3. One request for both lists. Falls back to the two separate polls
   //    against a backend that does not have /slaves/poll.
   FetchFleetPoll();

   // 4. Poll api for active market trades
   PollActiveTrades();

   // 5. Poll api for pending orders - MUST BE AFTER PollActiveTrades
   // for the Trigger/Active cross-reference logic to work correctly
   PollPendingOrders();

   // 6. Move any of our pending orders that has filled into the position
   //    mappings, BEFORE telemetry -- a position reported without its master
   //    ticket is recorded without one for good.
   PromoteTriggeredOrders();

   // 7. Only NOW ask which positions the master has closed. This used to run
   //    inside PollActiveTrades, i.e. off the active list alone and before the
   //    pending list for the same tick had even been fetched -- so a slave
   //    position whose master was still a pending order was closed on sight.
   //    It needs both lists, so it has to come after both polls.
   CheckForClosedTrades();

   // 8. Sync dashboard telemetry
   if(tick_counter >= 10)
   {
      SyncStateToBackend();
      tick_counter = 0;
   }

   // 9. Report closed deals -- every 60s, not every 5s. Scanning 48 hours of
   //    deal history is far more work than a telemetry post, and the record
   //    does not need to be current to the second. The backend's own inference
   //    covers the gap either way.
   if(close_report_counter >= 120)
   {
      ReportClosedDeals();
      close_report_counter = 0;
   }
}

// =====================================================================
// ================= CLOSED DEAL REPORTING (Phase 1) ===================
// =====================================================================
//
// The backend can already infer a close by noticing a position stop appearing
// in telemetry, so this is an ACCURACY upgrade, not a requirement -- an old EA
// still produces a complete history, just an approximate one. What reporting
// buys is the real close price and the commission and swap, which is the
// difference between "about $120" and the number on the account statement.
//
// It reads the terminal's own deal history and never places, modifies or closes
// anything. It is driven off DEAL_POSITION_ID rather than off g_mappings, so it
// catches every way a position can end -- SL, TP, master close, manual close,
// stop out -- including the ones no other code path notices.

#define CLOSE_LOOKBACK_HOURS 48

ulong g_reported_positions[];   // position ids already posted this session

//+------------------------------------------------------------------+
//| Remember which master ticket a slave position belongs to           |
//|                                                                    |
//| TS_P_<master> -> slave, used by the existing recovery path.        |
//| TS_M_<slave>  -> master, the reverse, which is what a closed deal  |
//| needs: history gives a position id and nothing else. It outlives   |
//| the mapping on purpose -- a position closes and RemoveMapping runs |
//| long before the deal is reported.                                  |
//+------------------------------------------------------------------+
void LinkPosition(long master_ticket, ulong slave_ticket)
{
   GlobalVariableSet("TS_P_" + IntegerToString(master_ticket), (double)slave_ticket);
   GlobalVariableSet("TS_M_" + IntegerToString((long)slave_ticket), (double)master_ticket);
}

bool IsPositionReported(ulong position_id)
{
   for(int i = 0; i < ArraySize(g_reported_positions); i++)
      if(g_reported_positions[i] == position_id) return true;
   return false;
}

void MarkPositionReported(ulong position_id)
{
   int size = ArraySize(g_reported_positions);
   ArrayResize(g_reported_positions, size + 1);
   g_reported_positions[size] = position_id;
}

//+------------------------------------------------------------------+
//| Broker server time -> ISO-8601 UTC                                 |
//|                                                                    |
//| Deal times are in BROKER server time, which is not UTC and differs |
//| per broker. TimeCurrent()-TimeGMT() is the broker's offset, so     |
//| subtracting it lands on GMT. Without this every timestamp would be |
//| out by 2-3 hours and would sort against the server's own UTC rows. |
//+------------------------------------------------------------------+
string IsoUTC(datetime server_time)
{
   datetime gmt = server_time - (TimeCurrent() - TimeGMT());
   MqlDateTime t;
   TimeToStruct(gmt, t);
   return StringFormat("%04d-%02d-%02dT%02d:%02d:%02d",
                       t.year, t.mon, t.day, t.hour, t.min, t.sec);
}

//+------------------------------------------------------------------+
//| What this stop actually costs, in the account's own currency       |
//|                                                                    |
//| ASK THE BROKER. `OrderCalcProfit` runs the same arithmetic that     |
//| will book the loss -- contract size, and the currency conversion    |
//| this account needs, since a EUR account trading XAUUSD does not     |
//| lose dollars.                                                       |
//|                                                                    |
//| The tick_value formula that used to live here is only as right as   |
//| SYMBOL_TRADE_TICK_VALUE, and on the live MetaQuotes demo that       |
//| number is wrong for gold: it reports 0.10 against a 100oz contract  |
//| priced in USD on a EUR account, where the true figure is 0.867 --   |
//| a 2.58 stop measured as EUR 25.80 instead of EUR 223.81. The EA     |
//| sized 1% of balance at 37.92 lots instead of 4.47, needed EUR 145k  |
//| of margin against EUR 100k, and the broker refused it with          |
//| [No money] on every trade. tick_value stays as the fallback for a   |
//| symbol OrderCalcProfit will not price, and nothing else.            |
//+------------------------------------------------------------------+
double LossOnStop(string symbol, double volume, double entry, double sl)
{
   if(volume <= 0.0 || entry <= 0.0 || sl <= 0.0) return 0.0;

   double loss = 0.0;
   ENUM_ORDER_TYPE direction = (sl < entry ? ORDER_TYPE_BUY : ORDER_TYPE_SELL);
   if(OrderCalcProfit(direction, symbol, volume, entry, sl, loss) && loss != 0.0)
      return MathAbs(loss);

   double tick_value = SymbolInfoDouble(symbol, SYMBOL_TRADE_TICK_VALUE);
   double tick_size  = SymbolInfoDouble(symbol, SYMBOL_TRADE_TICK_SIZE);
   if(tick_size <= 0.0 || tick_value <= 0.0) return 0.0;
   return MathAbs(entry - sl) / tick_size * tick_value * volume;
}

//+------------------------------------------------------------------+
//| Value of the stop distance in account currency = 1R                |
//+------------------------------------------------------------------+
double RiskAmount(string symbol, double volume, double open_price, double sl)
{
   if(sl <= 0.0 || volume <= 0.0) return 0.0;
   return LossOnStop(symbol, volume, open_price, sl);
}

string CloseReasonName(long reason)
{
   switch((int)reason)
   {
      case DEAL_REASON_SL:     return "sl";
      case DEAL_REASON_TP:     return "tp";
      case DEAL_REASON_SO:     return "stopout";
      case DEAL_REASON_EXPERT: return "master_close";
      case DEAL_REASON_CLIENT:
      case DEAL_REASON_MOBILE:
      case DEAL_REASON_WEB:    return "manual";
      default:                 return "";
   }
}

//+------------------------------------------------------------------+
//| Scan the deal history and post anything closed but not yet sent    |
//+------------------------------------------------------------------+
void ReportClosedDeals()
{
   datetime from = TimeCurrent() - CLOSE_LOOKBACK_HOURS * 3600;
   if(!HistorySelect(from, TimeCurrent() + 3600)) return;

   // PASS 1 -- one scan of the window, collecting only the position ids that
   // closed and are ours. Reading each position's deals inline here would make
   // the whole thing quadratic in the size of the history window.
   ulong candidates[];
   int   found = 0;
   for(int i = 0; i < HistoryDealsTotal(); i++)
   {
      ulong deal = HistoryDealGetTicket(i);
      if(deal == 0) continue;

      long entry = HistoryDealGetInteger(deal, DEAL_ENTRY);
      if(entry != DEAL_ENTRY_OUT && entry != DEAL_ENTRY_OUT_BY) continue;

      ulong position_id = (ulong)HistoryDealGetInteger(deal, DEAL_POSITION_ID);
      if(position_id == 0 || IsPositionReported(position_id)) continue;

      // Ours only. The reverse link is written when the position is opened and
      // dropped once the close has been accepted.
      if(!GlobalVariableCheck("TS_M_" + IntegerToString((long)position_id))) continue;

      ArrayResize(candidates, found + 1);
      candidates[found] = position_id;
      found++;
   }
   if(found == 0) return;

   // PASS 2 -- pull each position's own deals. HistorySelectByPosition replaces
   // the cache with just this position, which is why pass 1 had to finish first.
   string payload = "";
   int    count   = 0;
   ulong  batch[];        // only THIS batch's ids -- see the delete below

   for(int k = 0; k < found; k++)
   {
      ulong position_id = candidates[k];
      long master_ticket = (long)GlobalVariableGet("TS_M_" + IntegerToString((long)position_id));
      if(!HistorySelectByPosition((long)position_id)) continue;

      double open_price = 0.0, sl = 0.0, close_price = 0.0;
      double volume = 0.0, profit = 0.0, commission = 0.0, swap = 0.0;
      double in_volume = 0.0, out_volume = 0.0;
      datetime opened_at = 0, closed_at = 0;
      string symbol = "";
      int order_type = 0;
      long close_reason = -1;
      bool has_close = false;

      for(int j = 0; j < HistoryDealsTotal(); j++)
      {
         ulong d = HistoryDealGetTicket(j);
         if(d == 0) continue;
         long entry = HistoryDealGetInteger(d, DEAL_ENTRY);

         if(entry == DEAL_ENTRY_IN)
         {
            // The opening deal carries the entry price and the stop, which is
            // what turns a P&L into an R multiple.
            open_price = HistoryDealGetDouble(d, DEAL_PRICE);
            sl         = HistoryDealGetDouble(d, DEAL_SL);
            opened_at  = (datetime)HistoryDealGetInteger(d, DEAL_TIME);
            // A closing deal is the OPPOSITE side, so take the direction from
            // the opening one and there is nothing to invert.
            order_type = (HistoryDealGetInteger(d, DEAL_TYPE) == DEAL_TYPE_BUY) ? 0 : 1;
            if(symbol == "") symbol = HistoryDealGetString(d, DEAL_SYMBOL);
            // The FIRST entry's size, because that is what the risk was sized
            // on and therefore what an R multiple is measured against. The
            // running total below is a different question -- see the balance.
            if(volume == 0.0) volume = HistoryDealGetDouble(d, DEAL_VOLUME);
            in_volume += HistoryDealGetDouble(d, DEAL_VOLUME);
            // BOTH LEGS CARRY COMMISSION AND ONLY THE CLOSING ONE WAS READ, so
            // every close under-reported its own cost and the record came out
            // ABOVE the broker -- the wrong direction to be wrong on an account
            // with a fail line, and it scales with volume traded.
            //
            // Measured on the live fleet, 18 closed legs: FTMO splits the
            // charge evenly, so we booked exactly half and the missing entry
            // leg came to $12.75 on a1 against a broker gap of $12.77, and
            // $17.26 on a2 against $17.27. FundedNext charges the whole thing
            // on the ENTRY deal, so we booked 0.00 on every close and missed
            // all of it -- a constant $7.35/$7.34/$7.32 per lot across three
            // accounts with different trade counts, which is not a coincidence.
            //
            // Summing every deal is right whichever leg the broker charges: one
            // that bills entirely on the close adds 0.0 here and is unchanged.
            commission += HistoryDealGetDouble(d, DEAL_COMMISSION);
            swap       += HistoryDealGetDouble(d, DEAL_SWAP);
         }
         else if(entry == DEAL_ENTRY_OUT || entry == DEAL_ENTRY_OUT_BY)
         {
            // Summed, not assigned: a partially closed position has several
            // OUT deals and the trade's result is all of them together.
            close_price  = HistoryDealGetDouble(d, DEAL_PRICE);
            profit      += HistoryDealGetDouble(d, DEAL_PROFIT);
            commission  += HistoryDealGetDouble(d, DEAL_COMMISSION);
            swap        += HistoryDealGetDouble(d, DEAL_SWAP);
            closed_at    = (datetime)HistoryDealGetInteger(d, DEAL_TIME);
            close_reason = HistoryDealGetInteger(d, DEAL_REASON);
            if(symbol == "") symbol = HistoryDealGetString(d, DEAL_SYMBOL);
            out_volume  += HistoryDealGetDouble(d, DEAL_VOLUME);
            has_close = true;
         }
      }
      if(!has_close) continue;

      // A PARTIAL CLOSE IS NOT A CLOSE, and pass 1 cannot tell them apart: it
      // selects on a DEAL_ENTRY_OUT existing, and a position that has given
      // back 55% has one of those while still holding the other 45%.
      //
      // Reporting it there costs the trade twice. The server writes an
      // `execution_close` and marks the execution closed while the position is
      // live, so the record books a runner that has not finished at the P&L of
      // the leg that has -- and `MarkPositionReported` plus the `TS_M_` delete
      // below then retire the position for the rest of the session, so the
      // remaining 45% is never reported at all. The final result would be lost
      // for good, and `sweep_closes` would eventually infer something else in
      // its place.
      //
      // The volume balance is the test, not `PositionSelectByTicket`: a broker
      // can hand a partially closed position a NEW ticket (`CheckAndModifyTrade`
      // heals exactly that), so the deal history is the only thing that answers
      // reliably. It also covers a scale-in, where more went in than has come
      // back out. Half a lot step of slack absorbs the rounding.
      if(out_volume < in_volume - 0.001)
      {
         Print("[S] #", position_id, " partially closed (", out_volume, " of ",
               in_volume, " lots out) -- holding the report until the last leg");
         continue;
      }

      double risk = RiskAmount(symbol, volume, open_price, sl);

      if(count > 0) payload += ",";
      payload += StringFormat(
         "{\"slave_ticket\":%I64u,\"master_ticket\":%I64d,\"symbol\":\"%s\",\"order_type\":%d,"
         "\"volume\":%.2f,\"open_price\":%.5f,\"close_price\":%.5f,\"gross_pnl\":%.2f,"
         "\"commission\":%.2f,\"swap\":%.2f,%s\"close_reason\":\"%s\","
         "\"opened_at\":\"%s\",\"closed_at\":\"%s\"}",
         position_id, master_ticket, symbol, order_type,
         volume, open_price, close_price, profit, commission, swap,
         (risk > 0.0 ? StringFormat("\"risk_amount\":%.2f,", risk) : ""),
         CloseReasonName(close_reason),
         IsoUTC(opened_at == 0 ? closed_at : opened_at),
         IsoUTC(closed_at));

      ArrayResize(batch, count + 1);
      batch[count] = position_id;
      count++;

      // Marked whether or not the post lands, so a permanently rejected deal
      // cannot spin every minute. The reverse link below is the durable half:
      // it survives, so a lost report is re-sent after the next restart.
      MarkPositionReported(position_id);
   }

   if(count == 0) return;

   string body = "{\"slave_id\":\"" + SLAVE_ID + "\",\"deals\":[" + payload + "]}";
   if(PostClosedDeals(body))
   {
      Print("[S] reported ", count, " closed deal(s)");
      // Only THIS batch, and only on success. Dropping the link for a deal
      // whose post failed would lose it for good -- the next restart would
      // skip it as "not ours".
      for(int i = 0; i < count; i++)
         GlobalVariableDel("TS_M_" + IntegerToString((long)batch[i]));
   }
}

//+------------------------------------------------------------------+
//| POST closed deals. Silent on failure -- the backend infers closes  |
//| from telemetry anyway, so a dropped report costs precision, not    |
//| the record itself.                                                 |
//+------------------------------------------------------------------+
bool PostClosedDeals(string json_body)
{
   char   post_data[];
   char   result_data[];
   string result_headers;
   string headers = AuthHeader(true);

   StringToCharArray(json_body, post_data, 0, StringLen(json_body));
   int res = WebRequest("POST", API_URL + "/executions/closed", headers, 5000,
                        post_data, result_data, result_headers);
   if(res == 200) return true;
   Print("[S] closed-deal report failed: HTTP ", res);
   return false;
}

// =====================================================================
// ================= MARKET TRADE MANAGEMENT ===========================
// =====================================================================

//+------------------------------------------------------------------+
//| ONE request per tick instead of two                                 |
//|                                                                     |
//| `PollActiveTrades` and `PollPendingOrders` ran back to back on the   |
//| same timer, so five terminals put twenty requests a second into the  |
//| API for a fleet that takes a handful of trades a day. Every one of   |
//| them is a blocking `WebRequest`, and under Wine that is a wininet    |
//| call round-tripping through `wineserver` -- the VPS was spending     |
//| more CPU on the syscalls than on the copying, at 55,000 context      |
//| switches a second.                                                   |
//|                                                                     |
//| `/slaves/poll` answers both in one response. **The timer is          |
//| unchanged**, so nothing about when a slave learns of a trade moves;  |
//| this costs no latency at all. The two parsers below are untouched --  |
//| they are handed the array they always parsed, sliced out of the      |
//| combined body instead of arriving in a response of its own.          |
//+------------------------------------------------------------------+
//+------------------------------------------------------------------+
//| Slice one array field out of a flat JSON object.                    |
//|                                                                     |
//| Bracket depth, not a parser. The response is `{"trades":[...],       |
//| "orders":[...]}` and neither a symbol nor a status has ever          |
//| contained a bracket, so this is exact for the one body it reads.     |
//+------------------------------------------------------------------+
string JsonArrayField(string json, string key)
{
   string search = "\"" + key + "\":";
   int pos = StringFind(json, search);
   if(pos == -1) return "";

   int open = StringFind(json, "[", pos + StringLen(search));
   if(open == -1) return "";

   int depth = 0;
   int len   = StringLen(json);
   for(int i = open; i < len; i++)
   {
      ushort ch = StringGetCharacter(json, i);
      if(ch == '[')
         depth++;
      else if(ch == ']')
      {
         depth--;
         if(depth == 0) return StringSubstr(json, open, i - open + 1);
      }
   }
   return "";
}

//+------------------------------------------------------------------+
//| Fetch both lists, once, and decide what the two pollers do next     |
//+------------------------------------------------------------------+
void FetchFleetPoll()
{
   if(g_poll_absent)
   {
      g_poll_state = POLL_SEPARATE;
      return;
   }

   int code = 0;
   string response = SendHTTPGetEx(API_URL + "/slaves/poll", code);

   if(code == 404)
   {
      // An older backend. Stop asking -- retrying every 500 ms would make this
      // three requests a tick instead of the two it set out to replace.
      g_poll_absent = true;
      g_poll_state  = POLL_SEPARATE;
      Print("[S] /slaves/poll not on this backend. Using the two separate polls.");
      return;
   }

   if(response == "")
   {
      // A 503 (no fleet policy), a timeout, a refused connection. It ANSWERED,
      // in the sense that asking again immediately would get the same answer,
      // so the two pollers sit this tick out rather than repeating the failure.
      g_poll_state = POLL_ANSWERED_EMPTY;
      return;
   }

   g_poll_trades = JsonArrayField(response, "trades");
   g_poll_orders = JsonArrayField(response, "orders");

   if(g_poll_trades == "" || g_poll_orders == "")
   {
      // A 200 we could not read. Falling back is the safe direction: an empty
      // trades list means "the master closed everything", and inferring that
      // from a parse failure would flatten the fleet.
      g_poll_state = POLL_ANSWERED_EMPTY;
      Print("[S] /slaves/poll returned a body this EA could not read. Skipping the tick.");
      return;
   }

   g_poll_state = POLL_COMBINED;
}

//+------------------------------------------------------------------+
//| Poll the API for active master trades                               |
//+------------------------------------------------------------------+
// A TICKET IS 64-BIT. Reading it into an `int` wraps it, and this EA then
// drops it on `master_ticket > 0` -- silently, because a negative ticket looks
// exactly like an empty response. That is how six master trades in a row were
// routed, delivered, and copied by nobody: the master formatted a 152-billion
// identifier with %d, sent -2146193703, and every slave threw it away without
// a word in the log. Tickets are `long` from the JSON to the mapping table.
void PollActiveTrades()
{
   if(g_poll_state == POLL_ANSWERED_EMPTY) return;
   string response = (g_poll_state == POLL_COMBINED)
                     ? g_poll_trades
                     : SendHTTPGet(API_URL + "/trades/active");

   if(response == "") return;

   // It answered. An empty list is a real answer and means the master holds
   // nothing; a failure never reaches this line.
   g_active_answered = true;

   // Clear for current sync
   ArrayFree(g_api_active_tickets);

   int pos = 0;
   while(true)
   {
      int obj_start = StringFind(response, "{", pos);
      if(obj_start == -1) break;
      
      int obj_end = StringFind(response, "}", obj_start);
      if(obj_end == -1) break;
      
      string obj = StringSubstr(response, obj_start, obj_end - obj_start + 1);
      
      long   master_ticket = (long)ExtractJSONNumber(obj, "ticket");
      if(master_ticket == 0) master_ticket = (long)ExtractJSONNumber(obj, "master_ticket");
      
      string symbol        = ExtractJSONString(obj, "symbol");
      int    type          = (int)ExtractJSONNumber(obj, "type");
      if(type == 0 && StringFind(obj, "\"order_type\"") != -1) type = (int)ExtractJSONNumber(obj, "order_type");
      
      double lot_size      = ExtractJSONNumber(obj, "lot_size");
      if(lot_size == 0) lot_size = ExtractJSONNumber(obj, "volume");
      if(lot_size == 0) lot_size = ExtractJSONNumber(obj, "lots");
      
      double price         = ExtractJSONNumber(obj, "price");
      if(price == 0) price = ExtractJSONNumber(obj, "open_price");
      double sl            = ExtractJSONNumber(obj, "sl");
      double tp            = ExtractJSONNumber(obj, "tp");
      string status        = ExtractJSONString(obj, "status");
      // Set per PROP ACCOUNT on the server and sent per node, so the same
      // master trade arrives at two slaves carrying two different numbers.
      // Absent or 0 means an older backend -- fall back to ratio scaling.
      double risk_pct      = ExtractJSONNumber(obj, "risk_pct");

      if(master_ticket > 0 && status == "Open")
      {
         // The one active list. It was kept twice -- a local copy for the close
         // check and this global for the pending hand-off -- which is two
         // answers to one question waiting to disagree.
         int t_size = ArraySize(g_api_active_tickets);
         ArrayResize(g_api_active_tickets, t_size + 1);
         g_api_active_tickets[t_size] = master_ticket;
         
         // Master Triggered Native Handling: Hand off from pending state early
         if(IsOrderMapped(master_ticket))
         {
            int o_idx = GetOrderMappingIndex(master_ticket);
            if(o_idx != -1)
            {
               ulong s_ticket = g_order_mappings[o_idx].slave_ticket;
               
               bool is_still_pending = false;
               for(int o=0; o<OrdersTotal(); o++) {
                  if(OrderGetTicket(o) == s_ticket) { is_still_pending = true; break; }
               }
               
               if(is_still_pending)
               {
                  Print("[S] Master triggered. Slave #", s_ticket, " still pending. Forcing market entry.");
                  MqlTradeRequest r = {};
                  MqlTradeResult res = {};
                  r.action = TRADE_ACTION_REMOVE;
                  r.order = s_ticket;
                  if(OrderSend(r, res)) {
                     RemoveOrderMapping(o_idx);
                     // Let it fall through to AddToPending to quickly open as market!
                  }
                  else
                  {
                     Print("[S] ERR: Failed to delete pending order. Skipping forced entry string for now to avoid double trade. rc:", res.retcode);
                     pos = obj_end + 1;
                     continue;
                  }
               }
               else
               {
                  // It's no longer pending... it probably triggered!
                  // Do nothing here; let DeleteSlaveOrder natively handle the promotion.
                  pos = obj_end + 1;
                  continue;
               }
            }
         }

         // SMART HANDOFF: If we already have a mapping (position or pending), skip market entry
         if(IsMasterTicketMapped(master_ticket) || IsMasterTicketPending(master_ticket))
         {
            // Even if mapped, we should still handle modifications
            if(IsMasterTicketMapped(master_ticket))
            {
               CheckAndModifyTrade(master_ticket, lot_size, sl, tp);
            }
            pos = obj_end + 1;
            continue;
         }

         if(!IsOrderFailed(master_ticket) && !IsOrderInQueue(master_ticket))
         {
            // Note: Use AddToPending (replaces AddTradeToQueue in current file)
            AddToPending(master_ticket, symbol, type, lot_size, risk_pct, price, sl, tp);
         }
         else if(IsMasterTicketMapped(master_ticket))
         {
            CheckAndModifyTrade(master_ticket, lot_size, sl, tp);
         }
      }
      
      pos = obj_end + 1;
   }
}

//+------------------------------------------------------------------+
//| Add a market trade to the pending queue with random delay           |
//+------------------------------------------------------------------+
void AddToPending(long master_ticket, string symbol, int order_type,
                  double lot_size, double risk_pct,
                  double open_price, double sl, double tp)
{
   int size = ArraySize(g_pending);
   ArrayResize(g_pending, size + 1);

   int delay_ms = MIN_DELAY_MS + (MathRand() % (MAX_DELAY_MS - MIN_DELAY_MS + 1));

   g_pending[size].master_ticket = master_ticket;
   g_pending[size].symbol        = symbol;
   g_pending[size].order_type    = order_type;
   g_pending[size].lot_size      = lot_size;
   g_pending[size].risk_pct      = risk_pct;
   g_pending[size].open_price    = open_price;
   g_pending[size].sl            = sl;
   g_pending[size].tp            = tp;
   g_pending[size].execute_at    = TimeCurrent() + (int)(delay_ms / 1000);

   Print("[S] Q: ", symbol, " ", (order_type == 0 ? "B" : "S"),
         " ref:", master_ticket, " risk:", DoubleToString(risk_pct, 2), "%",
         " d:", delay_ms, "ms");
}

//+------------------------------------------------------------------+
//| Process pending market trades whose delay has expired               |
//+------------------------------------------------------------------+
void ProcessPendingTrades()
{
   for(int i = ArraySize(g_pending) - 1; i >= 0; i--)
   {
      if(TimeCurrent() >= g_pending[i].execute_at)
      {
         if(TryHeuristicMatchPosition(g_pending[i].master_ticket, g_pending[i].symbol,
                                      g_pending[i].order_type, g_pending[i].lot_size,
                                      g_pending[i].risk_pct, g_pending[i].open_price,
                                      g_pending[i].sl))
         {
            // Trade executed successfully during a previous timeout or manual overlap
            RemovePending(i);
            continue;
         }
         
         ExecuteMarketTrade(g_pending[i]);
         RemovePending(i);
      }
   }
}

//+------------------------------------------------------------------+
//| Execute a market trade with variance applied                        |
//+------------------------------------------------------------------+
void ExecuteMarketTrade(PendingTrade &trade)
{
   double scaled_lots = TargetLots(trade.symbol, trade.lot_size, trade.risk_pct,
                                   trade.open_price, trade.sl);
   if(scaled_lots <= 0.0)
   {
      // Almost always "no stop loss on the master's trade". Risk sizing needs
      // a distance, and the master's own volume is not a substitute -- see
      // TargetLots. Named explicitly, because "cannot size" on its own sends
      // the operator looking at the symbol's contract specs.
      if(trade.sl <= 0.0)
         Print("[S] SKIP ", trade.symbol, " #", trade.master_ticket,
               ": no stop loss, so no risk to size from. Set NO_STOP_LOTS to "
               "copy these at a fixed volume.");
      else
         Print("[S] ERR: cannot size ", trade.symbol, " (risk ", trade.risk_pct,
               "%, entry ", trade.open_price, ", sl ", trade.sl, ")");
      AddFailedOrder(trade.master_ticket);
      return;
   }

   // The account has to be able to CARRY the position, not merely want it.
   // A size the broker refuses is not a smaller trade, it is no trade at all
   // -- and the refusal reaches the operator as one line in a terminal log
   // nobody is reading. Cap DOWN only: less than the intended risk is safe,
   // more is the failure this whole system exists to avoid.
   scaled_lots = AffordableLots(trade.symbol, trade.order_type, scaled_lots);
   if(scaled_lots <= 0.0)
   {
      Print("[S] SKIP ", trade.symbol, " #", trade.master_ticket,
            ": not enough free margin for even the minimum volume.");
      AddFailedOrder(trade.master_ticket);
      return;
   }

   double point = SymbolInfoDouble(trade.symbol, SYMBOL_POINT);
   int    digits = (int)SymbolInfoInteger(trade.symbol, SYMBOL_DIGITS);
   double pip_value = point * 10;
   
   double sl_offset = ((MathRand() % 2001 - 1000) / 1000.0) * SL_VARIANCE_PIPS * pip_value;
   double tp_offset = ((MathRand() % 2001 - 1000) / 1000.0) * TP_VARIANCE_PIPS * pip_value;
   
   double adjusted_sl = (trade.sl > 0) ? NormalizeDouble(trade.sl + sl_offset, digits) : 0;
   double adjusted_tp = (trade.tp > 0) ? NormalizeDouble(trade.tp + tp_offset, digits) : 0;
   
   double ask = SymbolInfoDouble(trade.symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(trade.symbol, SYMBOL_BID);
   double price = (trade.order_type == 0) ? ask : bid;
   
   MqlTradeRequest request = {};
   MqlTradeResult  result  = {};
   
   request.action    = TRADE_ACTION_DEAL;
   request.symbol    = trade.symbol;
   request.volume    = scaled_lots;
   request.type      = (trade.order_type == 0) ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   request.price     = price;
   request.sl        = adjusted_sl;
   request.tp        = adjusted_tp;
   request.deviation = MAX_SLIPPAGE;
   request.magic     = MAGIC_NUMBER;
   request.comment      = "";
   request.type_filling = GetFillingMode(trade.symbol);
   request.type_time    = ORDER_TIME_GTC;
   
   datetime sent_at = TimeCurrent();
   bool sent = OrderSend(request, result);
   bool accepted = sent && (result.retcode == TRADE_RETCODE_DONE
                            || result.retcode == TRADE_RETCODE_PLACED);
   ulong slave_ticket = accepted ? result.order : 0;
   bool recovered = false;

   // Same rule as the pending path, and it matters more here: what would be
   // lost is an OPEN POSITION on a funded account, with nothing in this EA
   // that knows to close it when the master does.
   if(slave_ticket == 0)
   {
      slave_ticket = RecoverOpenedPosition(trade.symbol, (trade.order_type == 0),
                                           scaled_lots, sent_at - 2);
      recovered = (slave_ticket != 0);
   }

   if(slave_ticket != 0)
   {
      int size = ArraySize(g_mappings);
      ArrayResize(g_mappings, size + 1);
      g_mappings[size].master_ticket = trade.master_ticket;
      g_mappings[size].slave_ticket  = slave_ticket; // MT5 Position Identifier matches the originating Order Ticket
      g_mappings[size].master_sl     = trade.sl;
      g_mappings[size].master_tp     = trade.tp;
      g_mappings[size].master_lots   = trade.lot_size;
      g_mappings[size].intended_lots = scaled_lots;
      g_mappings[size].missing_polls = 0;
      LinkPosition(trade.master_ticket, slave_ticket);

      Print("[S] +", trade.symbol, " ", (trade.order_type == 0 ? "B" : "S"),
            " ", scaled_lots, " (risk ", DoubleToString(trade.risk_pct, 2), "%)",
            " sl:", adjusted_sl, " tp:", adjusted_tp,
            (recovered ? " [RECOVERED #" + IntegerToString((long)slave_ticket)
                       + " -- OrderSend said failed, the position existed]" : ""));
   }
   else if(sent)
   {
      Print("[S] ERR: fill rc:", result.retcode, " ", result.comment);
      AddFailedOrder(trade.master_ticket);
   }
   else
   {
      Print("[S] ERR: fill e:", GetLastError(), " ", trade.symbol, " ", scaled_lots,
            " (terminal holds no matching position -- genuinely not opened)");
      AddFailedOrder(trade.master_ticket);
   }
}

// Function FindAndMapPosition completely removed as it was inherently unsafe.

//+------------------------------------------------------------------+
//| Check and modify SL/TP if master has changed them                   |
//+------------------------------------------------------------------+
void CheckAndModifyTrade(long master_ticket, double master_lots, double new_sl, double new_tp)
{
   for(int i = 0; i < ArraySize(g_mappings); i++)
   {
      if(g_mappings[i].master_ticket == master_ticket)
      {
         bool updated = false;
         
         // 1. Auto-Heal: Check if broker swapped ticket via partial close split
         if(!PositionSelectByTicket(g_mappings[i].slave_ticket))
         {
            ulong new_ticket = 0;
            for(int k = 0; k < PositionsTotal(); k++)
            {
               ulong current_pos = PositionGetTicket(k);
               if(PositionGetInteger(POSITION_IDENTIFIER) == (long)g_mappings[i].slave_ticket)
               {
                  new_ticket = current_pos;
                  break;
               }
            }
            if(new_ticket > 0)
            {
               Print("[S] Auto- healed swapped slave ticket: ", g_mappings[i].slave_ticket, " -> ", new_ticket);
               g_mappings[i].slave_ticket = new_ticket;
            }
            else
            {
               return; // Position missing naturally, CheckForClosedTrades will handle removal
            }
         }
         
         if(PositionSelectByTicket(g_mappings[i].slave_ticket))
         {
            string symbol = PositionGetString(POSITION_SYMBOL);
            double pos_vol = PositionGetDouble(POSITION_VOLUME);

            // The master's own reduction, applied to what WE opened. Re-sizing
            // from scratch here was wrong twice over: the jitter in the sizing
            // functions makes two calls disagree by up to LOT_VARIANCE_PCT, and
            // under risk sizing the balance moves between polls -- either one
            // reads as a partial close the master never made, and the position
            // gets whittled down a slice per poll.
            double opened_at_master = g_mappings[i].master_lots;
            double target_vol = pos_vol;
            if(opened_at_master > 0.0 && master_lots > 0.0)
               target_vol = BrokerLots(symbol, g_mappings[i].intended_lots
                                               * (master_lots / opened_at_master));

            // A SCALE-IN IS NOT MIRRORED, and that is deliberate rather than
            // missing. Adding volume to a funded account is a new risk, so it
            // has to answer the same gates an entry does -- the daily floor,
            // the fleet cap, the fail-line proximity -- and none of them are
            // reachable from here. Copying it blind would put size on an
            // account the router had already decided to stop sending to. Said
            // out loud so it is a decision on the record and not a silence.
            if(target_vol > pos_vol + 0.001)
               Print("[S] master increased #", master_ticket, " to ", master_lots,
                     " lots -- NOT mirrored (we hold ", pos_vol, ")");

            // --- Check Partial Close ---
            if(target_vol < pos_vol - 0.001)
            {
               double diff = pos_vol - target_vol;
               double min_lot = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MIN);
               double lot_step = SymbolInfoDouble(symbol, SYMBOL_VOLUME_STEP);
               double max_lot = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MAX);

               diff = MathFloor(diff / lot_step) * lot_step;
               diff = NormalizeDouble(diff, 2);

               if(diff >= min_lot)
               {
                  if(diff > max_lot) diff = max_lot;
                  
                  MqlTradeRequest req = {};
                  MqlTradeResult  res = {};
                  req.action = TRADE_ACTION_DEAL;
                  req.position = g_mappings[i].slave_ticket;
                  req.symbol = symbol;
                  req.volume = diff;
                  int type = (int)PositionGetInteger(POSITION_TYPE);
                  req.type = (type == POSITION_TYPE_BUY) ? ORDER_TYPE_SELL : ORDER_TYPE_BUY;
                  req.price = (type == POSITION_TYPE_BUY) ? SymbolInfoDouble(symbol, SYMBOL_BID) : SymbolInfoDouble(symbol, SYMBOL_ASK);
                  req.deviation = MAX_SLIPPAGE;
                  req.magic = MAGIC_NUMBER;
                  req.type_filling = GetFillingMode(symbol);
                  
                  if(OrderSend(req, res)) {
                     Print("[S] Partial close ", diff, " lots mapped to #", master_ticket);
                  } else {
                     Print("[S] ERR partial close e:", GetLastError());
                  }
               }
               else
               {
                  // A SLICE SMALLER THAN THE MINIMUM LOT CANNOT BE TAKEN, and
                  // the whole point of risk sizing is that our position is a
                  // fraction of the master's -- so the master closing 55% of
                  // 1.00 lots is us closing 55% of 0.02, which the broker will
                  // not do below its own step. We hold the lot rather than
                  // rounding it to a full exit: the master is still in the
                  // trade, and closing all of it would turn "took some profit"
                  // into "left". It is printed because otherwise the fleet
                  // silently stops copying an instruction it did receive.
                  Print("[S] #", master_ticket, " partial close of ", pos_vol,
                        " -> ", target_vol, " is under the ", min_lot,
                        " minimum -- holding the position whole");
               }
            }

            // --- Check SL/TP Changes ---
            if(MathAbs(new_sl - g_mappings[i].master_sl) > _Point ||
               MathAbs(new_tp - g_mappings[i].master_tp) > _Point)
            {
               double pip_value = SymbolInfoDouble(symbol, SYMBOL_POINT) * 10;
               int digits = (int)SymbolInfoInteger(symbol, SYMBOL_DIGITS);
               
               double sl_offset = ((MathRand() % 2001 - 1000) / 1000.0) * SL_VARIANCE_PIPS * pip_value;
               double tp_offset = ((MathRand() % 2001 - 1000) / 1000.0) * TP_VARIANCE_PIPS * pip_value;
               
               double adjusted_sl = (new_sl > 0) ? NormalizeDouble(new_sl + sl_offset, digits) : 0;
               double adjusted_tp = (new_tp > 0) ? NormalizeDouble(new_tp + tp_offset, digits) : 0;
               
               MqlTradeRequest request = {};
               MqlTradeResult  result  = {};
               
               request.action   = TRADE_ACTION_SLTP;
               request.position = g_mappings[i].slave_ticket;
               request.symbol   = symbol;
               request.sl       = adjusted_sl;
               request.tp       = adjusted_tp;
               
               if(OrderSend(request, result))
               {
                  if(result.retcode == TRADE_RETCODE_DONE) {
                     Print("[S] ~mod sl=", adjusted_sl, " tp=", adjusted_tp);
                     updated = true;
                  }
               }
            }
            else
            {
               updated = true; // No change needed
            }
         }
         else
         {
            // Position missing, CheckForClosedTrades will handle local removal soon
            return; 
         }
         
         // Only update state if successful, so we retry next tick on failure
         if(updated)
         {
            g_mappings[i].master_sl = new_sl;
            g_mappings[i].master_tp = new_tp;
         }
         break;
      }
   }
}

//+------------------------------------------------------------------+
//| Check for trades closed on master                                   |
//|                                                                     |
//| A POSITION IS CLOSED ONLY WHEN THE MASTER TICKET IS IN NEITHER LIST, |
//| AND ONLY WHEN IT HAS BEEN IN NEITHER LIST TWICE RUNNING.             |
//|                                                                     |
//| This used to read absence from /trades/active alone as "the master   |
//| closed it", and that is false in the ordinary course of a pending    |
//| order. The slave's entry price carries anti-detection jitter, so     |
//| roughly half the fleet gets a limit price BETTER than the master's   |
//| and therefore fills BEFORE the master does. In that window the       |
//| master ticket is still a pending order: present in /orders/pending,  |
//| absent from /trades/active. The old check promoted the filled order  |
//| into g_mappings and killed it on the next tick.                      |
//|                                                                     |
//| Measured live on master #57988693421, a XAUUSD buy limit:            |
//|   13:04:02.466  slave places its limit at 4376.69 (master: 4376.54)  |
//|   13:04:15.626  the slave's limit FILLS -- 1.7s before the master's  |
//|   13:04:16.060  promoted into g_mappings                             |
//|   13:04:16.617  CLOSED here, for -$39.12                             |
//|   13:04:17.335  the master's own trigger finally lands               |
//|   13:04:22.730  reopened, because the mapping was gone -- so the     |
//|                 account took the same signal twice                   |
//| Two of five slaves did this on one order. The two that escaped had   |
//| jitter the other way and filled 0.4s before the trigger, i.e. inside |
//| one poll interval -- luck, not design.                               |
//|                                                                      |
//| The second miss covers the ~130ms in which the master's ticket has    |
//| left /orders/pending (POST /orders/triggered) and not yet reached     |
//| /trades/active (POST /trades/open). It costs one extra tick on a      |
//| genuine close and buys immunity to every transient of that shape.     |
//+------------------------------------------------------------------+
#define CLOSE_CONFIRM_POLLS 2

void CheckForClosedTrades()
{
   // Never infer a close from a poll that did not answer. An empty list is
   // "the master holds nothing"; a timeout is not, and flattening the fleet on
   // a network blip is the worst thing this function can do.
   if(!g_active_answered || !g_pending_answered) return;

   for(int i = ArraySize(g_mappings) - 1; i >= 0; i--)
   {
      long master_ticket = g_mappings[i].master_ticket;
      bool found = false;

      for(int j = 0; j < ArraySize(g_api_active_tickets); j++)
      {
         if(g_api_active_tickets[j] == master_ticket) { found = true; break; }
      }

      // Still a pending order on the master. It has not entered, so there is
      // nothing for it to have closed -- we are simply ahead of it.
      if(!found)
      {
         for(int j = 0; j < ArraySize(g_api_pending_tickets); j++)
         {
            if(g_api_pending_tickets[j] == master_ticket) { found = true; break; }
         }
      }

      if(found)
      {
         g_mappings[i].missing_polls = 0;
         continue;
      }

      g_mappings[i].missing_polls++;
      if(g_mappings[i].missing_polls < CLOSE_CONFIRM_POLLS)
      {
         Print("[S] #", master_ticket, " absent from both lists (",
               g_mappings[i].missing_polls, "/", CLOSE_CONFIRM_POLLS,
               ") -- waiting before closing.");
         continue;
      }

      CloseSlavePosition(i);
   }
}

//+------------------------------------------------------------------+
//| Close a slave position                                              |
//+------------------------------------------------------------------+
void CloseSlavePosition(int mapping_index)
{
   ulong slave_ticket = g_mappings[mapping_index].slave_ticket;
   
   if(!PositionSelectByTicket(slave_ticket))
   {
      Print("[S] already gone.");
      RemoveMapping(mapping_index);
      return;
   }
   
   string symbol    = PositionGetString(POSITION_SYMBOL);
   double volume    = PositionGetDouble(POSITION_VOLUME);
   int    pos_type  = (int)PositionGetInteger(POSITION_TYPE);
   
   double ask = SymbolInfoDouble(symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(symbol, SYMBOL_BID);
   double close_price = (pos_type == POSITION_TYPE_BUY) ? bid : ask;
   
   MqlTradeRequest request = {};
   MqlTradeResult  result  = {};
   
   request.action    = TRADE_ACTION_DEAL;
   request.position  = slave_ticket;
   request.symbol    = symbol;
   request.volume    = volume;
   request.type      = (pos_type == POSITION_TYPE_BUY) ? ORDER_TYPE_SELL : ORDER_TYPE_BUY;
   request.price     = close_price;
   request.deviation = MAX_SLIPPAGE;
   request.magic        = MAGIC_NUMBER;
   request.type_filling = GetFillingMode(symbol);
   request.type_time    = ORDER_TIME_GTC;
   
   if(OrderSend(request, result))
   {
      if(result.retcode == TRADE_RETCODE_DONE || result.retcode == TRADE_RETCODE_PLACED)
         Print("[S] -closed ", symbol);
      else
         Print("[S] ERR: close rc:", result.retcode);
   }
   else
      Print("[S] ERR: close e:", GetLastError());
   
   RemoveMapping(mapping_index);
}

// =====================================================================
// ================ PENDING ORDER MANAGEMENT ===========================
// =====================================================================

//+------------------------------------------------------------------+
//| Poll the API for pending orders                                     |
//+------------------------------------------------------------------+
void PollPendingOrders()
{
   if(g_poll_state == POLL_ANSWERED_EMPTY) return;
   string response = (g_poll_state == POLL_COMBINED)
                     ? g_poll_orders
                     : SendHTTPGet(API_URL + "/orders/pending");

   if(response == "") return;

   g_pending_answered = true;

   int order_count = 0;
   long master_orders_from_api[];

   // Republished every tick for CheckForClosedTrades. A ticket in here has not
   // entered the market on the master yet, so it cannot have been closed.
   ArrayFree(g_api_pending_tickets);

   int pos = 0;
   while(true)
   {
      int obj_start = StringFind(response, "{", pos);
      if(obj_start == -1) break;
      
      int obj_end = StringFind(response, "}", obj_start);
      if(obj_end == -1) break;
      
      string obj = StringSubstr(response, obj_start, obj_end - obj_start + 1);
      
      long   master_ticket = (long)ExtractJSONNumber(obj, "master_ticket");
      string symbol        = ExtractJSONString(obj, "symbol");
      int    order_type    = (int)ExtractJSONNumber(obj, "order_type");
      double lot_size      = ExtractJSONNumber(obj, "lot_size");
      double price         = ExtractJSONNumber(obj, "price");
      // The second price of a STOP LIMIT. 0 for every other type, and 0 from a
      // backend older than schema v15 -- which the placement path refuses
      // rather than guessing at.
      double stoplimit     = ExtractJSONNumber(obj, "stoplimit");
      double sl            = ExtractJSONNumber(obj, "sl");
      double tp            = ExtractJSONNumber(obj, "tp");
      string status        = ExtractJSONString(obj, "status");
      double risk_pct      = ExtractJSONNumber(obj, "risk_pct");

      if(master_ticket > 0 && status == "Pending")
      {
         ArrayResize(master_orders_from_api, order_count + 1);
         master_orders_from_api[order_count] = master_ticket;
         order_count++;

         int p_size = ArraySize(g_api_pending_tickets);
         ArrayResize(g_api_pending_tickets, p_size + 1);
         g_api_pending_tickets[p_size] = master_ticket;

         if(!IsOrderMapped(master_ticket) && !IsOrderInQueue(master_ticket) && !IsOrderFailed(master_ticket))
         {
            AddOrderToQueue(master_ticket, symbol, order_type, lot_size, risk_pct,
                            price, stoplimit, sl, tp);
         }
         else if(IsOrderMapped(master_ticket))
         {
            // Check for modifications
            CheckAndModifyOrder(master_ticket, price, stoplimit, sl, tp);
         }
      }
      
      pos = obj_end + 1;
   }
   
   // Check for deleted/triggered orders
   CheckForDeletedOrders(master_orders_from_api, order_count);
}

//+------------------------------------------------------------------+
//| Add a pending order to the delay queue                               |
//+------------------------------------------------------------------+
void AddOrderToQueue(long master_ticket, string symbol, int order_type,
                     double lot_size, double risk_pct,
                     double price, double stoplimit, double sl, double tp)
{
   int size = ArraySize(g_pending_orders);
   ArrayResize(g_pending_orders, size + 1);

   int delay_ms = MIN_DELAY_MS + (MathRand() % (MAX_DELAY_MS - MIN_DELAY_MS + 1));

   g_pending_orders[size].master_ticket = master_ticket;
   g_pending_orders[size].symbol        = symbol;
   g_pending_orders[size].order_type    = order_type;
   g_pending_orders[size].lot_size      = lot_size;
   g_pending_orders[size].risk_pct      = risk_pct;
   g_pending_orders[size].price         = price;
   g_pending_orders[size].stoplimit     = stoplimit;
   g_pending_orders[size].sl            = sl;
   g_pending_orders[size].tp            = tp;
   g_pending_orders[size].execute_at    = TimeCurrent() + (int)(delay_ms / 1000);
   
   string type_name = GetOrderTypeName(order_type);
   Print("[S] Q pnd: ", symbol, " ", type_name,
         " @", price, " d:", delay_ms, "ms");
}

//+------------------------------------------------------------------+
//| Process queued pending orders whose delay has expired                |
//+------------------------------------------------------------------+
void ProcessPendingOrderQueue()
{
   for(int i = ArraySize(g_pending_orders) - 1; i >= 0; i--)
   {
      if(TimeCurrent() >= g_pending_orders[i].execute_at)
      {
         ExecutePendingOrder(g_pending_orders[i]);
         RemovePendingOrder(i);
      }
   }
}

//+------------------------------------------------------------------+
//| Execute a pending order with variance                                |
//+------------------------------------------------------------------+
void ExecutePendingOrder(PendingOrderQueue &order)
{
   // SIZED OFF WHERE IT WILL FILL, not off the market and not off the trigger.
   // A pending order's risk is the distance from its ENTRY to its stop, and for
   // the two STOP LIMIT types the entry is `stoplimit` -- `price` is only the
   // level that arms it. On the order that prompted this support (a stop at
   // 5727.17 against a limit at 4375.82) sizing off the trigger would have been
   // wrong by a factor of four, and wrong in the dangerous direction.
   double entry = (order.stoplimit > 0.0) ? order.stoplimit : order.price;
   double scaled_lots = TargetLots(order.symbol, order.lot_size, order.risk_pct,
                                   entry, order.sl);
   if(scaled_lots <= 0.0)
   {
      if(order.sl <= 0.0)
         Print("[S] SKIP pnd ", order.symbol, " #", order.master_ticket,
               ": no stop loss, so no risk to size from. Set NO_STOP_LOTS to "
               "copy these at a fixed volume.");
      else
         Print("[S] ERR: cannot size pnd ", order.symbol, " (risk ", order.risk_pct,
               "%, entry ", entry, ", sl ", order.sl, ")");
      AddFailedOrder(order.master_ticket);
      return;
   }

   double point = SymbolInfoDouble(order.symbol, SYMBOL_POINT);
   int    digits = (int)SymbolInfoInteger(order.symbol, SYMBOL_DIGITS);
   double pip_value = point * 10;
   
   // Apply price variance. ONE offset moves BOTH prices of a stop limit, and
   // that is deliberate: jittering them independently would change the DISTANCE
   // between the trigger and the limit, and enough of that inverts their
   // relationship and the broker rejects the order outright. Shifting the whole
   // structure keeps it valid and still makes two slaves look different.
   double price_offset = ((MathRand() % 2001 - 1000) / 1000.0) * PRICE_VARIANCE_PIPS * pip_value;
   double adjusted_price = NormalizeDouble(order.price + price_offset, digits);
   double adjusted_stoplimit = (order.stoplimit > 0)
                             ? NormalizeDouble(order.stoplimit + price_offset, digits) : 0;
   
   // Apply SL/TP variance
   double sl_offset = ((MathRand() % 2001 - 1000) / 1000.0) * SL_VARIANCE_PIPS * pip_value;
   double tp_offset = ((MathRand() % 2001 - 1000) / 1000.0) * TP_VARIANCE_PIPS * pip_value;
   
   double adjusted_sl = (order.sl > 0) ? NormalizeDouble(order.sl + sl_offset, digits) : 0;
   double adjusted_tp = (order.tp > 0) ? NormalizeDouble(order.tp + tp_offset, digits) : 0;
   
   // Map order type
   ENUM_ORDER_TYPE mt5_type;
   switch(order.order_type)
   {
      case 2: mt5_type = ORDER_TYPE_BUY_LIMIT;  break;
      case 3: mt5_type = ORDER_TYPE_SELL_LIMIT; break;
      case 4: mt5_type = ORDER_TYPE_BUY_STOP;   break;
      case 5: mt5_type = ORDER_TYPE_SELL_STOP;  break;
      case 6: mt5_type = ORDER_TYPE_BUY_STOP_LIMIT;  break;
      case 7: mt5_type = ORDER_TYPE_SELL_STOP_LIMIT; break;
      default: 
         Print("[S] ERR: unknown type: ", order.order_type);
         return;
   }

   // A stop limit without its second price is not placeable, and guessing one
   // would put a real order on a real account at a price nobody chose.
   if((order.order_type == 6 || order.order_type == 7) && adjusted_stoplimit <= 0)
   {
      Print("[S] SKIP pnd ", order.symbol, " #", order.master_ticket,
            ": ", GetOrderTypeName(order.order_type), " with no limit price. "
            "The master EA must send `stoplimit` -- update it.");
      AddFailedOrder(order.master_ticket);
      return;
   }
   
   MqlTradeRequest request = {};
   MqlTradeResult  result  = {};
   
   request.action       = TRADE_ACTION_PENDING;
   request.symbol       = order.symbol;
   request.volume       = scaled_lots;
   request.type         = mt5_type;
   request.price        = adjusted_price;
   // Ignored by MT5 for every type that is not a stop limit, so it is set
   // unconditionally rather than behind a branch that could fall out of step
   // with the type mapping above.
   request.stoplimit    = adjusted_stoplimit;
   request.sl           = adjusted_sl;
   request.tp           = adjusted_tp;
   request.magic        = MAGIC_NUMBER;
   request.comment      = "";
   request.type_filling = GetFillingMode(order.symbol);
   request.type_time    = ORDER_TIME_GTC;
   
   datetime sent_at = TimeCurrent();
   bool sent = OrderSend(request, result);
   bool accepted = sent && (result.retcode == TRADE_RETCODE_DONE
                            || result.retcode == TRADE_RETCODE_PLACED);
   ulong slave_ticket = accepted ? result.order : 0;
   bool recovered = false;

   // The send could not account for itself -- see RecoverPlacedOrder above.
   // Ask the terminal before believing the order does not exist.
   if(slave_ticket == 0)
   {
      slave_ticket = RecoverPlacedOrder(order.symbol, mt5_type, scaled_lots,
                                        adjusted_price, sent_at - 2);
      if(slave_ticket == 0)
      {
         // It may already have filled: in MT5 the position inherits the
         // order's ticket, so this is the same thing one step later.
         bool is_buy = (order.order_type == 2 || order.order_type == 4
                        || order.order_type == 6);
         slave_ticket = RecoverOpenedPosition(order.symbol, is_buy,
                                              scaled_lots, sent_at - 2);
      }
      recovered = (slave_ticket != 0);
   }

   if(slave_ticket != 0)
   {
      int size = ArraySize(g_order_mappings);
      ArrayResize(g_order_mappings, size + 1);
      g_order_mappings[size].master_ticket = order.master_ticket;
      g_order_mappings[size].slave_ticket  = slave_ticket;
      g_order_mappings[size].master_price  = order.price;
      g_order_mappings[size].master_stoplimit = order.stoplimit;
      g_order_mappings[size].master_sl     = order.sl;
      g_order_mappings[size].master_tp     = order.tp;
      g_order_mappings[size].master_lots   = order.lot_size;
      g_order_mappings[size].intended_lots = scaled_lots;
      GlobalVariableSet("TS_O_" + IntegerToString(order.master_ticket), (double)slave_ticket);

      string type_name = GetOrderTypeName(order.order_type);
      Print("[S] +pnd ", order.symbol, " ", type_name,
            " ", scaled_lots, " @", adjusted_price,
            (adjusted_stoplimit > 0 ? " -> limit " + DoubleToString(adjusted_stoplimit, digits) : ""),
            " sl:", adjusted_sl, " tp:", adjusted_tp,
            // Loud on purpose. It means the send lied and the terminal was
            // right, which is a thing to notice rather than to smooth over.
            (recovered ? " [RECOVERED #" + IntegerToString((long)slave_ticket)
                       + " -- OrderSend said failed, the order existed]" : ""));
   }
   else if(sent)
   {
      Print("[S] ERR: pnd rc:", result.retcode, " ", result.comment);
      AddFailedOrder(order.master_ticket);
   }
   else
   {
      Print("[S] ERR: pnd e:", GetLastError(), " ", order.symbol,
            " (terminal holds no matching order -- genuinely not placed)");
      // Track as failed to prevent infinite retry
      AddFailedOrder(order.master_ticket);
   }
}

//+------------------------------------------------------------------+
//| Check and modify pending orders if master has changed them          |
//+------------------------------------------------------------------+
void CheckAndModifyOrder(long master_ticket, double new_price, double new_stoplimit,
                         double new_sl, double new_tp)
{
   for(int i = 0; i < ArraySize(g_order_mappings); i++)
   {
      if(g_order_mappings[i].master_ticket == master_ticket)
      {
         if(MathAbs(new_price - g_order_mappings[i].master_price) > _Point ||
            MathAbs(new_stoplimit - g_order_mappings[i].master_stoplimit) > _Point ||
            MathAbs(new_sl - g_order_mappings[i].master_sl) > _Point ||
            MathAbs(new_tp - g_order_mappings[i].master_tp) > _Point)
         {
            // Check if our slave order still exists
            bool slave_order_exists = false;
            for(int j = 0; j < OrdersTotal(); j++)
            {
               if(OrderGetTicket(j) == g_order_mappings[i].slave_ticket)
               {
                  slave_order_exists = true;
                  break;
               }
            }
            
            if(!slave_order_exists)
            {
               // Order already triggered or deleted locally
               RemoveOrderMapping(i);
               return;
            }
            
            // Select the order to get its symbol
            if(!OrderSelect(g_order_mappings[i].slave_ticket))
               return;
            
            string symbol = OrderGetString(ORDER_SYMBOL);
            double pip_value = SymbolInfoDouble(symbol, SYMBOL_POINT) * 10;
            int digits = (int)SymbolInfoInteger(symbol, SYMBOL_DIGITS);
            
            double price_offset = ((MathRand() % 2001 - 1000) / 1000.0) * PRICE_VARIANCE_PIPS * pip_value;
            double sl_offset = ((MathRand() % 2001 - 1000) / 1000.0) * SL_VARIANCE_PIPS * pip_value;
            double tp_offset = ((MathRand() % 2001 - 1000) / 1000.0) * TP_VARIANCE_PIPS * pip_value;
            
            double adjusted_price = NormalizeDouble(new_price + price_offset, digits);
            // The same single offset, for the same reason as on placement: the
            // gap between the trigger and the limit has to survive the jitter.
            double adjusted_stoplimit = (new_stoplimit > 0)
                                      ? NormalizeDouble(new_stoplimit + price_offset, digits) : 0;
            double adjusted_sl = (new_sl > 0) ? NormalizeDouble(new_sl + sl_offset, digits) : 0;
            double adjusted_tp = (new_tp > 0) ? NormalizeDouble(new_tp + tp_offset, digits) : 0;
            
            MqlTradeRequest request = {};
            MqlTradeResult  result  = {};
            
            request.action = TRADE_ACTION_MODIFY;
            request.order     = g_order_mappings[i].slave_ticket;
            request.price     = adjusted_price;
            request.stoplimit = adjusted_stoplimit;
            request.sl        = adjusted_sl;
            request.tp        = adjusted_tp;
            
            if(OrderSend(request, result))
            {
               if(result.retcode == TRADE_RETCODE_DONE) {
                  Print("[S] ~pnd p=", adjusted_price,
                        (adjusted_stoplimit > 0 ? " limit=" + DoubleToString(adjusted_stoplimit, digits) : ""),
                        " sl=", adjusted_sl, " tp=", adjusted_tp);
                  g_order_mappings[i].master_price     = new_price;
                  g_order_mappings[i].master_stoplimit = new_stoplimit;
                  g_order_mappings[i].master_sl        = new_sl;
                  g_order_mappings[i].master_tp        = new_tp;
               }
            }
         }
         break;
      }
   }
}

//+------------------------------------------------------------------+
//| Promote any of OUR pending orders that has become a position.       |
//|                                                                     |
//| This used to happen only inside DeleteSlaveOrder, i.e. only once the |
//| MASTER's order had vanished from /orders/pending -- so a slave order |
//| that filled in the seconds after it was placed sat in                |
//| g_order_mappings with a live position behind it. Telemetry resolves  |
//| a position's master ticket from g_mappings alone, so that position   |
//| was reported with master_ticket 0, the backend wrote an execution    |
//| row with 0, and the calendar -- which joins decisions to executions  |
//| ON master_ticket -- drew the account as SKIPPED on a trade it had    |
//| actually taken. Observed live: order placed 17:49:43, filled by      |
//| 17:49:48, promoted 17:49:57. A nine-second hole.                     |
//|                                                                     |
//| Running it on its own timer closes the hole to one tick; the         |
//| fallback in SyncStateToBackend closes what is left of it.            |
//+------------------------------------------------------------------+
void PromoteTriggeredOrders()
{
   for(int i = ArraySize(g_order_mappings) - 1; i >= 0; i--)
   {
      ulong slave_ticket = g_order_mappings[i].slave_ticket;

      // Still pending? Then there is nothing to promote.
      bool pending = false;
      for(int j = 0; j < OrdersTotal(); j++)
      {
         if(OrderGetTicket(j) == slave_ticket) { pending = true; break; }
      }
      if(pending) continue;

      if(PromoteOrderToPosition(i))
         RemoveOrderMapping(i);
      // Not a position either: leave it. DeleteSlaveOrder owns that case,
      // because only the master's order list can say whether it was cancelled.
   }
}

//+------------------------------------------------------------------+
//| Move one order mapping into the position mappings, if its order    |
//| has filled. Returns false if no position answers to it.            |
//+------------------------------------------------------------------+
bool PromoteOrderToPosition(int mapping_index)
{
   long  master_ticket = g_order_mappings[mapping_index].master_ticket;
   ulong slave_ticket  = g_order_mappings[mapping_index].slave_ticket;

   for(int i = 0; i < PositionsTotal(); i++)
   {
      ulong pos_ticket = PositionGetTicket(i);
      if(pos_ticket == 0) continue;

      // MT5: a triggered pending order becomes a position whose ticket is the
      // order's, and whose POSITION_IDENTIFIER is the same value. Both are
      // checked because a broker that renumbers still keeps the identifier.
      if(pos_ticket != slave_ticket &&
         PositionGetInteger(POSITION_IDENTIFIER) != (long)slave_ticket)
         continue;

      int size = ArraySize(g_mappings);
      ArrayResize(g_mappings, size + 1);
      g_mappings[size].master_ticket = master_ticket;
      g_mappings[size].slave_ticket  = pos_ticket;
      g_mappings[size].master_sl     = PositionGetDouble(POSITION_SL);
      g_mappings[size].master_tp     = PositionGetDouble(POSITION_TP);
      g_mappings[size].master_lots   = g_order_mappings[mapping_index].master_lots;
      g_mappings[size].intended_lots = g_order_mappings[mapping_index].intended_lots;
      // A freshly promoted order starts clean. It is exactly the case this
      // counter exists for: the master's own order may not have triggered yet.
      g_mappings[size].missing_polls = 0;
      LinkPosition(master_ticket, pos_ticket);
      GlobalVariableDel("TS_O_" + IntegerToString(master_ticket));
      Print("[S] Pnd triggered -> promoted to pos ", PositionGetString(POSITION_SYMBOL));
      return true;
   }
   return false;
}

//+------------------------------------------------------------------+
//| Check for deleted/triggered orders on master                        |
//+------------------------------------------------------------------+
void CheckForDeletedOrders(long &api_orders[], int count)
{
   for(int i = ArraySize(g_order_mappings) - 1; i >= 0; i--)
   {
      bool found = false;
      for(int j = 0; j < count; j++)
      {
         if(api_orders[j] == g_order_mappings[i].master_ticket)
         {
            found = true;
            break;
         }
      }
      
      if(!found)
      {
         // Master pending order was deleted or triggered - evaluate removal/promotion
         DeleteSlaveOrder(i);
      }
   }
}

//+------------------------------------------------------------------+
//| Delete a slave pending order                                        |
//+------------------------------------------------------------------+
void DeleteSlaveOrder(int mapping_index)
{
   long master_ticket = g_order_mappings[mapping_index].master_ticket;
   ulong slave_ticket = g_order_mappings[mapping_index].slave_ticket;
   
   // Check if slave order still exists as a pending order
   bool exists = false;
   for(int i = 0; i < OrdersTotal(); i++)
   {
      if(OrderGetTicket(i) == slave_ticket)
      {
         exists = true;
         break;
      }
   }
   
   if(!exists)
   {
      // Pending order is gone - did it TRIGGER (become a position), or was it
      // cancelled? PromoteTriggeredOrders normally gets there first; this is
      // the same question asked from the other side.
      if(!PromoteOrderToPosition(mapping_index))
         Print("[S] Pnd already gone (deleted).");

      RemoveOrderMapping(mapping_index);
      return;
   }
   
   // 1. Double-Check against the Dashboard: If the Master Order is gone from 'Pending' 
   // but is now in the 'Active/Market' Trades list, we SHOUD NOT delete our slave order.
   // Instead, we let it live until it triggers naturally (or we catch it in the promotion check next loop).
   for(int k = 0; k < ArraySize(g_api_active_tickets); k++)
   {
      if(g_api_active_tickets[k] == master_ticket)
      {
         Print("[S] Master Pending #", master_ticket, " is now ACTIVE. Keeping slave order #", slave_ticket);
         return; // ABORT DELETION.
      }
   }

   // Order still exists as pending - delete it
   MqlTradeRequest request = {};
   MqlTradeResult  result  = {};
   
   request.action = TRADE_ACTION_REMOVE;
   request.order  = slave_ticket;
   
   if(OrderSend(request, result))
   {
      if(result.retcode == TRADE_RETCODE_DONE)
      {
         Print("[S] -pnd del success");
         RemoveOrderMapping(mapping_index); // ONLY REMOVE IF SUCCESSFUL
      }
      else
      {
         Print("[S] ERR: pnd del rejected rc:", result.retcode, " (keeping mapping)");
      }
   }
   else
   {
      Print("[S] ERR: del send failed e:", GetLastError(), " (keeping mapping)");
   }
}

// =====================================================================
// ==================== SHARED UTILITIES ===============================
// =====================================================================

//+------------------------------------------------------------------+
//| The fixed volume for a trade that arrived with no stop loss         |
//|                                                                     |
//| Not a scaling function. There is nothing to scale FROM: the master's |
//| lots are a demo's lots and its account size is not a ratio to        |
//| anything. This is the operator's fixed answer to "copy a stopless    |
//| trade at what size", jittered like every other volume so two slaves  |
//| do not post identical tickets.                                       |
//+------------------------------------------------------------------+
double NoStopLots(string symbol)
{
   if(NO_STOP_LOTS <= 0.0) return 0.0;

   double variance = LOT_VARIANCE_PCT / 100.0;
   double lots = NO_STOP_LOTS * (1.0 + ((MathRand() % 2001 - 1000) / 1000.0) * variance);
   return BrokerLots(symbol, lots);
}

//+------------------------------------------------------------------+
//| Round a volume to what the broker will actually accept             |
//+------------------------------------------------------------------+
double BrokerLots(string symbol, double lots)
{
   double min_lot  = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MIN);
   double max_lot  = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MAX);
   double lot_step = SymbolInfoDouble(symbol, SYMBOL_VOLUME_STEP);
   if(lot_step <= 0.0) lot_step = 0.01;

   lots = MathFloor(lots / lot_step) * lot_step;
   if(lots < min_lot) lots = min_lot;
   if(lots > max_lot) lots = max_lot;
   return NormalizeDouble(lots, 2);
}

//+------------------------------------------------------------------+
//| The most of that volume this account can actually afford to hold   |
//|                                                                    |
//| MARGIN_SAFETY leaves room for the spread and for the swing between |
//| calculating and filling; a position that consumes the last euro of |
//| free margin is one tick from a stop out.                            |
//+------------------------------------------------------------------+
#define MARGIN_SAFETY 0.90

double AffordableLots(string symbol, int order_type, double lots)
{
   if(lots <= 0.0) return 0.0;

   ENUM_ORDER_TYPE direction = (order_type == 0 ? ORDER_TYPE_BUY : ORDER_TYPE_SELL);
   double price = SymbolInfoDouble(symbol, direction == ORDER_TYPE_BUY
                                           ? SYMBOL_ASK : SYMBOL_BID);
   double margin = 0.0;
   if(price <= 0.0 || !OrderCalcMargin(direction, symbol, lots, price, margin)
      || margin <= 0.0)
      return lots;   // cannot price it -- let the broker have the last word

   double room = AccountInfoDouble(ACCOUNT_MARGIN_FREE) * MARGIN_SAFETY;
   if(margin <= room) return lots;

   double affordable = BrokerLots(symbol, lots * room / margin);
   double min_lot    = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MIN);
   if(affordable < min_lot) return 0.0;

   Print("[S] WARN: ", symbol, " sized ", DoubleToString(lots, 2),
         " lots needs ", DoubleToString(margin, 2),
         " margin and only ", DoubleToString(room, 2),
         " is free -- cut to ", DoubleToString(affordable, 2),
         ". THE TRADE IS NOW SMALLER THAN ITS RISK SETTING.");
   return affordable;
}

//+------------------------------------------------------------------+
//| Lots that put RISK_PCT of THIS account's balance on the stop       |
//|                                                                    |
//| The server decides the percent -- it is a property of the prop     |
//| account, set with `fleetctl.py account risk` -- and the terminal    |
//| turns it into lots, because the contract specs live here and        |
//| nowhere else. Inverse of RiskAmount() above, and it must stay that  |
//| way: that function is what reports realised R back.                 |
//|                                                                    |
//| The distance comes from the MASTER's entry and stop, not from this  |
//| account's jittered ones. It is the trade's intended risk; our own   |
//| fill is a few points away and the stop is nudged +/- 2 pips, so     |
//| sizing off those would make the risk depend on slippage.            |
//+------------------------------------------------------------------+
double RawRiskLots(string symbol, double risk_pct, double entry, double sl)
{
   if(risk_pct <= 0.0 || sl <= 0.0 || entry <= 0.0) return 0.0;

   double distance = MathAbs(entry - sl);
   if(distance <= 0.0) return 0.0;

   // Inverse of RiskAmount(), and it has to stay that way: that function is
   // what reports realised R back, so the two must be one measure.
   double loss_per_lot = LossOnStop(symbol, 1.0, entry, sl);
   if(loss_per_lot <= 0.0) return 0.0;

   // Balance, not equity: the firm measures its limits on the balance, and
   // sizing off equity makes every open position change the next trade's size.
   double risk_money = AccountInfoDouble(ACCOUNT_BALANCE) * risk_pct / 100.0;
   if(risk_money <= 0.0) return 0.0;

   return risk_money / loss_per_lot;
}

//+------------------------------------------------------------------+
//| The same, jittered and rounded to what the broker accepts          |
//+------------------------------------------------------------------+
double RiskLots(string symbol, double risk_pct, double entry, double sl)
{
   double lots = RawRiskLots(symbol, risk_pct, entry, sl);
   if(lots <= 0.0) return 0.0;

   // The same anti-correlation jitter the ratio path applies. It perturbs how
   // much R this account realises on a shared outcome -- `execution_noise_std`
   // in the model -- and never changes whether the trade wins.
   double variance = LOT_VARIANCE_PCT / 100.0;
   lots *= 1.0 + ((MathRand() % 2001 - 1000) / 1000.0) * variance;

   double final_lots = BrokerLots(symbol, lots);

   // Clamping UP to the broker's minimum silently overshoots the risk, and on
   // a prop account that is the failure this whole system exists to avoid. It
   // is still taken -- refusing would strand a seat on a technicality -- but
   // the real number is printed so it is never a surprise in the statement.
   double unjittered = RawRiskLots(symbol, risk_pct, entry, sl);
   if(unjittered > 0.0 && final_lots > unjittered * 1.25)
      Print("[S] WARN: broker min lot forces ",
            DoubleToString(risk_pct * final_lots / unjittered, 2),
            "% risk on ", symbol, ", asked for ", DoubleToString(risk_pct, 2), "%");

   return final_lots;
}

//+------------------------------------------------------------------+
//| What this account should trade for one master signal               |
//|                                                                    |
//| Risk sizing when the server sent a percent AND the trade has a      |
//| stop. There is no second sizing rule: `master_lots` is a demo's      |
//| volume and carries no information about this account. A trade with   |
//| no stop falls to NO_STOP_LOTS, which is 0 -- skip -- unless the      |
//| operator set one.                                                    |
//+------------------------------------------------------------------+
double TargetLots(string symbol, double master_lots, double risk_pct,
                  double entry, double sl)
{
   double lots = RiskLots(symbol, risk_pct, entry, sl);
   if(lots > 0.0) return lots;
   return NoStopLots(symbol);
}

//+------------------------------------------------------------------+
//| The same target WITHOUT jitter -- what we would have opened        |
//|                                                                    |
//| The heuristic matchers below look for a position this EA already    |
//| opened but lost the mapping to, and they identify it by volume. So  |
//| they need the centre of the distribution, not another draw from it: |
//| `TargetLots` jitters, and matching a jittered figure against a      |
//| jittered figure doubles the spread the tolerance has to cover.      |
//+------------------------------------------------------------------+
double ExpectedLots(string symbol, double master_lots, double risk_pct,
                    double entry, double sl)
{
   double lots = RawRiskLots(symbol, risk_pct, entry, sl);
   if(lots > 0.0) return lots;
   return NO_STOP_LOTS;   // the unjittered centre of NoStopLots()
}

//+------------------------------------------------------------------+
//| Get order type name string                                          |
//+------------------------------------------------------------------+
string GetOrderTypeName(int type)
{
   switch(type)
   {
      case 2: return "BUY LIMIT";
      case 3: return "SELL LIMIT";
      case 4: return "BUY STOP";
      case 5: return "SELL STOP";
      case 6: return "BUY STOP LIMIT";
      case 7: return "SELL STOP LIMIT";
      default: return "UNKNOWN";
   }
}

//+------------------------------------------------------------------+
//| Request headers. No credential -- this EA and the API share a box    |
//| and talk over 127.0.0.1, so a key here would authenticate a call to  |
//| itself. Caddy refuses these paths from off the machine.              |
//|                                                                      |
//| X-Node-Id is IDENTITY, not authentication, and it is required:       |
//| /trades/active routes per account, so a request that does not say    |
//| which slave is asking is served nothing.                             |
//+------------------------------------------------------------------+
string AuthHeader(bool with_json = false)
{
   string headers = "";
   if(with_json)
      headers += "Content-Type: application/json\r\n";
   headers += "X-Node-Id: " + SLAVE_ID + "\r\n";
   return headers;
}

//+------------------------------------------------------------------+
//| HTTP GET request                                                    |
//+------------------------------------------------------------------+
string SendHTTPGet(string url)
{
   int ignored = 0;
   return SendHTTPGetEx(url, ignored);
}

//+------------------------------------------------------------------+
//| The same, but it tells you WHICH answer it got.                    |
//|                                                                    |
//| The combined poll needs to tell a 404 -- an older backend that does |
//| not have the endpoint, and never will -- from a 503 or a timeout,   |
//| which are this tick's problem and nobody's fault. One is a reason   |
//| to stop asking forever; the other is a reason to ask again in half  |
//| a second. Every other caller wants neither, hence the wrapper.      |
//+------------------------------------------------------------------+
string SendHTTPGetEx(string url, int &http_code)
{
   char   post_data[];
   char   result_data[];
   string result_headers;
   string headers = AuthHeader();

   ArrayResize(post_data, 0);

   int res = WebRequest("GET", url, headers, 5000, post_data, result_data, result_headers);
   http_code = res;

   if(res == 200)
      return CharArrayToString(result_data);

   if(res == 401 || res == 403)
   {
      // These paths take no credential, so a 401 here means the request never
      // reached the loopback service -- it went through the public domain and
      // Caddy refused it. Named, because otherwise it reads as a backend fault.
      Print("[S] REFUSED (HTTP ", res, "). API_URL must be the loopback address ",
            "http://127.0.0.1:8080, not the public domain. Currently: ", API_URL);
      return "";
   }

   if(res == -1)
   {
      int err = GetLastError();
      if(err == 4060)
         Print("[S] URL blocked. Whitelist: ", API_URL);
   }
   
   return "";
}

//+------------------------------------------------------------------+
//| JSON parsing utilities                                              |
//+------------------------------------------------------------------+
double ExtractJSONNumber(string json, string key)
{
   string search = "\"" + key + "\":";
   int pos = StringFind(json, search);
   if(pos == -1) return 0;
   
   pos += StringLen(search);
   while(pos < StringLen(json) && StringGetCharacter(json, pos) == ' ')
      pos++;
   
   int end = pos;
   while(end < StringLen(json))
   {
      int ch = StringGetCharacter(json, end);
      if(ch != '-' && ch != '.' && (ch < '0' || ch > '9'))
         break;
      end++;
   }
   
   string num_str = StringSubstr(json, pos, end - pos);
   return StringToDouble(num_str);
}

string ExtractJSONString(string json, string key)
{
   string search = "\"" + key + "\":\"";
   int pos = StringFind(json, search);
   if(pos == -1) return "";
   
   pos += StringLen(search);
   int end = StringFind(json, "\"", pos);
   if(end == -1) return "";
   
   return StringSubstr(json, pos, end - pos);
}

// =====================================================================
// ================== MAPPING MANAGEMENT ===============================
// =====================================================================

//--- Position mappings
bool IsMasterTicketMapped(long master_ticket)
{
   for(int i = 0; i < ArraySize(g_mappings); i++)
      if(g_mappings[i].master_ticket == master_ticket) return true;
   return false;
}

bool IsMasterTicketPending(long master_ticket)
{
   for(int i = 0; i < ArraySize(g_pending); i++)
      if(g_pending[i].master_ticket == master_ticket) return true;
   return false;
}

void RemoveMapping(int index)
{
   GlobalVariableDel("TS_P_" + IntegerToString(g_mappings[index].master_ticket));
   int size = ArraySize(g_mappings);
   for(int i = index; i < size - 1; i++)
      g_mappings[i] = g_mappings[i + 1];
   ArrayResize(g_mappings, size - 1);
}

void RemovePending(int index)
{
   int size = ArraySize(g_pending);
   for(int i = index; i < size - 1; i++)
      g_pending[i] = g_pending[i + 1];
   ArrayResize(g_pending, size - 1);
}

//--- Pending order mappings
int GetOrderMappingIndex(long master_ticket)
{
   for(int i = 0; i < ArraySize(g_order_mappings); i++)
      if(g_order_mappings[i].master_ticket == master_ticket) return i;
   return -1;
}

bool IsOrderMapped(long master_ticket)
{
   for(int i = 0; i < ArraySize(g_order_mappings); i++)
      if(g_order_mappings[i].master_ticket == master_ticket) return true;
   return false;
}

bool IsOrderInQueue(long master_ticket)
{
   for(int i = 0; i < ArraySize(g_pending_orders); i++)
      if(g_pending_orders[i].master_ticket == master_ticket) return true;
   return false;
}

bool IsOrderFailed(long master_ticket)
{
   for(int i = 0; i < ArraySize(g_failed_orders); i++)
      if(g_failed_orders[i] == master_ticket) return true;
   return false;
}

//+------------------------------------------------------------------+
//| Send Telemetry HTTP POST (Silent, no retries, 1s timeout)           |
//+------------------------------------------------------------------+
void SendTelemetryHTTPPost(string url, string json_body)
{
   char   post_data[];
   char   result_data[];
   string result_headers;
   string headers = AuthHeader(true);

   StringToCharArray(json_body, post_data, 0, StringLen(json_body));
   WebRequest("POST", url, headers, 1000, post_data, result_data, result_headers);
}

//+------------------------------------------------------------------+
//| Sync complete slave account state and live trades to dashboard     |
//+------------------------------------------------------------------+
void SyncStateToBackend()
{
   double balance = AccountInfoDouble(ACCOUNT_BALANCE);
   double equity  = AccountInfoDouble(ACCOUNT_EQUITY);
   double margin  = AccountInfoDouble(ACCOUNT_MARGIN_LEVEL);
   string broker  = AccountInfoString(ACCOUNT_COMPANY);
   
   string json = "{";
   json += "\"slave_id\":\"" + SLAVE_ID + "\",";
   json += "\"account\":{";
   json += "\"broker\":\"" + broker + "\",";
   // 0 = "I do not know". The server fills it from the prop account this node
   // is bound to, which survives a promotion; a number typed in here would not.
   json += "\"initial_balance\":0,";
   json += "\"balance\":" + DoubleToString(balance, 2) + ",";
   json += "\"equity\":" + DoubleToString(equity, 2) + ",";
   json += "\"margin_level\":" + DoubleToString(margin, 2);
   json += "},";
   json += "\"trades\":[";
   
   bool first = true;
   
   for(int i = 0; i < PositionsTotal(); i++)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket > 0)
      {
         string symbol = PositionGetString(POSITION_SYMBOL);
         int type      = (int)PositionGetInteger(POSITION_TYPE);
         double vol    = PositionGetDouble(POSITION_VOLUME);
         double price  = PositionGetDouble(POSITION_PRICE_OPEN);
         double sl     = PositionGetDouble(POSITION_SL);
         double tp     = PositionGetDouble(POSITION_TP);
         double profit = PositionGetDouble(POSITION_PROFIT) + PositionGetDouble(POSITION_SWAP);
         
         long master_ticket = 0;
         for(int j = 0; j < ArraySize(g_mappings); j++)
         {
            if(g_mappings[j].slave_ticket == ticket)
            {
               master_ticket = g_mappings[j].master_ticket;
               break;
            }
         }
         // A position born from one of OUR pending orders, in the tick before
         // PromoteTriggeredOrders moves it across. Reporting 0 here is what put
         // an executed trade on the calendar as SKIPPED: the backend keys an
         // execution on the master ticket it is first told, and never revises
         // it. There is no ambiguity to resolve -- the order ticket IS the
         // position ticket -- so answer from the order mappings.
         if(master_ticket == 0)
         {
            long identifier = PositionGetInteger(POSITION_IDENTIFIER);
            for(int j = 0; j < ArraySize(g_order_mappings); j++)
            {
               ulong mapped = g_order_mappings[j].slave_ticket;
               if(mapped == ticket || (long)mapped == identifier)
               {
                  master_ticket = g_order_mappings[j].master_ticket;
                  break;
               }
            }
         }

         if(!first) json += ",";
         json += "{";
         json += "\"master_ticket\":" + IntegerToString(master_ticket) + ",";
         json += "\"slave_ticket\":" + IntegerToString(ticket) + ",";
         json += "\"symbol\":\"" + symbol + "\",";
         json += "\"type\":" + IntegerToString(type) + ",";
         json += "\"volume\":" + DoubleToString(vol, 2) + ",";
         json += "\"price\":" + DoubleToString(price, 5) + ",";
         json += "\"sl\":" + DoubleToString(sl, 5) + ",";
         json += "\"tp\":" + DoubleToString(tp, 5) + ",";
         json += "\"profit\":" + DoubleToString(profit, 2);
         json += "}";
         first = false;
      }
   }
   
   for(int i = 0; i < OrdersTotal(); i++)
   {
      ulong ticket = OrderGetTicket(i);
      if(ticket > 0)
      {
         int type = (int)OrderGetInteger(ORDER_TYPE);
         if(type >= ORDER_TYPE_BUY_LIMIT && type <= ORDER_TYPE_SELL_STOP)
         {
            string symbol = OrderGetString(ORDER_SYMBOL);
            double vol    = OrderGetDouble(ORDER_VOLUME_CURRENT);
            double price  = OrderGetDouble(ORDER_PRICE_OPEN);
            double sl     = OrderGetDouble(ORDER_SL);
            double tp     = OrderGetDouble(ORDER_TP);
            
            long master_ticket = 0;
            for(int j = 0; j < ArraySize(g_order_mappings); j++)
            {
               if(g_order_mappings[j].slave_ticket == ticket)
               {
                  master_ticket = g_order_mappings[j].master_ticket;
                  break;
               }
            }
            
            if(!first) json += ",";
            json += "{";
            json += "\"master_ticket\":" + IntegerToString(master_ticket) + ",";
            json += "\"slave_ticket\":" + IntegerToString(ticket) + ",";
            json += "\"symbol\":\"" + symbol + "\",";
            json += "\"type\":" + IntegerToString(type) + ",";
            json += "\"volume\":" + DoubleToString(vol, 2) + ",";
            json += "\"price\":" + DoubleToString(price, 5) + ",";
            json += "\"sl\":" + DoubleToString(sl, 5) + ",";
            json += "\"tp\":" + DoubleToString(tp, 5) + ",";
            json += "\"profit\":0.0";
            json += "}";
            first = false;
         }
      }
   }
   
   json += "]}";
   
   string url = API_URL + "/slaves/sync";
   SendTelemetryHTTPPost(url, json);
}

//+------------------------------------------------------------------+
//| Heuristic Mapping: Try to find an existing unmapped position        |
//+------------------------------------------------------------------+
bool TryHeuristicMatchPosition(long master_ticket, string symbol, int order_type,
                               double master_lots, double risk_pct,
                               double entry, double sl)
{
   // Sized the same way the order would have been, or this stops recognising
   // our own positions the moment risk sizing is in play -- and an unrecognised
   // position means the trade is opened a SECOND time.
   double base_lots = ExpectedLots(symbol, master_lots, risk_pct, entry, sl);
   double lot_step = SymbolInfoDouble(symbol, SYMBOL_VOLUME_STEP);
   double max_variance = base_lots * (LOT_VARIANCE_PCT / 100.0);
   double lot_tolerance = MathMax(lot_step, max_variance * 2.0); // Allow safe margin for rounding
   
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong pos_ticket = PositionGetTicket(i);
      if(pos_ticket > 0)
      {
         // Skip if already mapped
         bool already_mapped = false;
         for(int j = 0; j < ArraySize(g_mappings); j++)
         {
            if(g_mappings[j].slave_ticket == pos_ticket)
            {
               already_mapped = true;
               break;
            }
         }
         if(already_mapped) continue;
         
         // Check criteria
         if(PositionGetString(POSITION_SYMBOL) == symbol &&
            PositionGetInteger(POSITION_TYPE) == order_type &&
            (MAGIC_NUMBER == 0 || PositionGetInteger(POSITION_MAGIC) == MAGIC_NUMBER))
         {
            double pos_volume = PositionGetDouble(POSITION_VOLUME);
            if(MathAbs(pos_volume - base_lots) <= lot_tolerance)
            {
               // Match found!
               int size = ArraySize(g_mappings);
               ArrayResize(g_mappings, size + 1);
               g_mappings[size].master_ticket = master_ticket;
               g_mappings[size].slave_ticket  = pos_ticket;
               g_mappings[size].master_sl     = PositionGetDouble(POSITION_SL);
               g_mappings[size].master_tp     = PositionGetDouble(POSITION_TP);
               // Adopted, not opened by us: what the master held at ITS entry is
               // unknowable here, so leave the pair at zero. `CheckAndModifyTrade`
               // reads that as "no baseline" and declines to infer a partial
               // close rather than inferring one from a guess.
               g_mappings[size].master_lots   = 0.0;
               g_mappings[size].intended_lots = pos_volume;
               g_mappings[size].missing_polls = 0;
               LinkPosition(master_ticket, pos_ticket);
               Print("[S] heuristic linked pos ", symbol);
               return true;
            }
         }
      }
   }
   return false;
}

//+------------------------------------------------------------------+
//| Heuristic Mapping: Try to find an existing unmapped pending order   |
//+------------------------------------------------------------------+
bool TryHeuristicMatchPending(int master_ticket, string symbol, int order_type,
                              double master_lots, double master_price,
                              double risk_pct, double sl)
{
   double base_lots = ExpectedLots(symbol, master_lots, risk_pct, master_price, sl);
   double lot_step = SymbolInfoDouble(symbol, SYMBOL_VOLUME_STEP);
   double max_variance = base_lots * (LOT_VARIANCE_PCT / 100.0);
   double lot_tolerance = MathMax(lot_step, max_variance * 2.0);
   
   double pip_value = SymbolInfoDouble(symbol, SYMBOL_POINT) * 10;
   double price_tolerance = PRICE_VARIANCE_PIPS * pip_value * 2.0; // Allow safe margin
   
   ENUM_ORDER_TYPE mt5_type;
   switch(order_type)
   {
      case 2: mt5_type = ORDER_TYPE_BUY_LIMIT;  break;
      case 3: mt5_type = ORDER_TYPE_SELL_LIMIT; break;
      case 4: mt5_type = ORDER_TYPE_BUY_STOP;   break;
      case 5: mt5_type = ORDER_TYPE_SELL_STOP;  break;
      default: return false;
   }
   
   for(int i = OrdersTotal() - 1; i >= 0; i--)
   {
      ulong order_ticket = OrderGetTicket(i);
      if(order_ticket > 0)
      {
         // Skip if already mapped
         bool already_mapped = false;
         for(int j = 0; j < ArraySize(g_order_mappings); j++)
         {
            if(g_order_mappings[j].slave_ticket == order_ticket)
            {
               already_mapped = true;
               break;
            }
         }
         if(already_mapped) continue;
         
         if(OrderGetString(ORDER_SYMBOL) == symbol &&
            OrderGetInteger(ORDER_TYPE) == mt5_type &&
            (MAGIC_NUMBER == 0 || OrderGetInteger(ORDER_MAGIC) == MAGIC_NUMBER))
         {
            double ord_volume = OrderGetDouble(ORDER_VOLUME_INITIAL);
            double ord_price  = OrderGetDouble(ORDER_PRICE_OPEN);
            
            if(MathAbs(ord_volume - base_lots) <= lot_tolerance &&
               MathAbs(ord_price - master_price) <= price_tolerance)
            {
               // Match found!
               int size = ArraySize(g_order_mappings);
               ArrayResize(g_order_mappings, size + 1);
               g_order_mappings[size].master_ticket = master_ticket;
               g_order_mappings[size].slave_ticket  = order_ticket;
               g_order_mappings[size].master_price  = ord_price;
               g_order_mappings[size].master_stoplimit = OrderGetDouble(ORDER_PRICE_STOPLIMIT);
               g_order_mappings[size].master_sl     = OrderGetDouble(ORDER_SL);
               g_order_mappings[size].master_tp     = OrderGetDouble(ORDER_TP);
               g_order_mappings[size].master_lots   = 0.0;
               g_order_mappings[size].intended_lots = ord_volume;
               GlobalVariableSet("TS_O_" + IntegerToString(master_ticket), (double)order_ticket);
               Print("[S] heuristic linked pnd ", symbol);
               return true;
            }
         }
      }
   }
   return false;
}

void AddFailedOrder(long master_ticket)
{
   if(!IsOrderFailed(master_ticket))
   {
      int size = ArraySize(g_failed_orders);
      ArrayResize(g_failed_orders, size + 1);
      g_failed_orders[size] = master_ticket;
   }
}

void RemoveOrderMapping(int index)
{
   GlobalVariableDel("TS_O_" + IntegerToString(g_order_mappings[index].master_ticket));
   int size = ArraySize(g_order_mappings);
   for(int i = index; i < size - 1; i++)
      g_order_mappings[i] = g_order_mappings[i + 1];
   ArrayResize(g_order_mappings, size - 1);
}

void RemovePendingOrder(int index)
{
   int size = ArraySize(g_pending_orders);
   for(int i = index; i < size - 1; i++)
      g_pending_orders[i] = g_pending_orders[i + 1];
   ArrayResize(g_pending_orders, size - 1);
}

//+------------------------------------------------------------------+
//| OnTick - not used but required                                      |
//+------------------------------------------------------------------+
void OnTick()
{
   // All logic handled by OnTimer
}
//+------------------------------------------------------------------+
