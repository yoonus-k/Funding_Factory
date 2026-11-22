//+------------------------------------------------------------------+
//|                                            TradeSyncMaster.mq5   |
//|                              Trade Sync Engine - Master EA       |
//|                    Broadcasts trades & orders to the API          |
//+------------------------------------------------------------------+
#property copyright "Trade Sync Engine"
#property version   "2.00"
#property strict

//--- Input Parameters
//
//  THIS TERMINAL IS THE SIGNAL SOURCE, AND IT LIVES OUTSIDE THE VPS.
//
//  It is where the trader actually places trades -- most likely a demo. It
//  holds no seat, takes no ladder rung, has no phase to pass and no drawdown
//  limit; it is not part of the fleet and its balance is not part of the
//  bankroll. **Its lot size is not copied.** Each slave sizes from its own
//  prop account's risk percent applied to the master's entry and stop, so what
//  is placed here can be 0.01 lots or 10 and the fleet trades the same.
//
//  Because it is off the VPS, API_URL is the public domain and the request is
//  authenticated -- unlike the slaves, which reach the API over loopback. Put
//  the same URL in Tools > Options > Expert Advisors > Allow WebRequest.
//
//  MASTER_KEY is TRADESYNC_MASTER_KEY from the server's tradesync.env. It is NOT the
//  control-centre key: this one opens and closes trades, that one can halt the
//  fleet and reset the database, and only one of them belongs in an EA input
//  on a laptop.
//
//  IT SHIPS EMPTY, AND MUST STAY EMPTY IN THE REPOSITORY. Type the key into the
//  EA's inputs in the terminal -- that is what an input is for, it survives a
//  recompile, and it keeps a working credential out of a file that gets
//  committed. A default pasted here was committed once already.
//
//  **API_URL SHIPS EMPTY FOR THE SAME REASON, AND IT WAS NOT.** It carried one
//  operator's real domain, so a fresh compile of this EA posted every trade the
//  trader placed at somebody else's fleet -- a live signal-injection path
//  created by a default. An input value is saved in the chart's .chr, so a
//  terminal that already has it keeps it across a recompile; only a freshly
//  attached chart has to be told, which is correct.
input string   API_URL        = "";                           // API Base URL (public) -- REQUIRED
input string   MASTER_ID      = "Master_01";                  // Dashboard ID
input string   MASTER_KEY     = "";                           // TRADESYNC_MASTER_KEY (required off-VPS)
input int      RETRY_ATTEMPTS = 3;                            // Max retry attempts on failure
input int      RETRY_DELAY_MS = 1000;                         // Delay between retries (ms)

//--- Global Variables - Positions
struct SentPos { ulong ticket; long identifier; };
SentPos  g_sent_positions[];    // Array of position tickets already broadcast

//--- Global Variables - Pending Orders
long     g_sent_orders[];     // Array of pending order tickets already broadcast
double   g_order_prices[];    // Saved prices for modification detection
double   g_order_sl[];        // Saved SL for modification detection
double   g_order_tp[];        // Saved TP for modification detection
// A STOP LIMIT carries a SECOND price -- the limit it places once the stop
// is touched -- and dragging the order on the chart moves it. Tracked like
// the other three, or a modification that changed only the limit would
// never be broadcast and the fleet would sit on a stale entry.
double   g_order_stoplimit[]; // ORDER_PRICE_STOPLIMIT (0 for every other type)

//+------------------------------------------------------------------+
//| Expert initialization function                                     |
//+------------------------------------------------------------------+
int OnInit()
{
   EventSetMillisecondTimer(500); // Poll every 500ms
   Print("[M] Ready. Endpoint: ", API_URL);

   // The one misconfiguration that fails silently rather than loudly: an empty
   // key against a loopback URL is correct and common (master on the VPS), and
   // an empty key against the public domain gets a 401 on the FIRST TRADE and
   // not before -- by which time the trade is placed here and copied nowhere.
   if(StringLen(MASTER_KEY) == 0 && StringFind(API_URL, "127.0.0.1") < 0
      && StringFind(API_URL, "localhost") < 0)
      Print("[M] *** MASTER_KEY is empty and API_URL is not loopback. Every post ",
            "will be refused with 401. Set it to TRADESYNC_MASTER_KEY from the server's ",
            "tradesync.env.");
   
   // Sync existing open positions and pending orders on startup
   SyncExistingPositions();
   SyncExistingOrders();
   
   return(INIT_SUCCEEDED);
}

//+------------------------------------------------------------------+
//| Expert deinitialization function                                    |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   EventKillTimer();
   Print("[M] Stopped. Code: ", reason);
}

//+------------------------------------------------------------------+
//| Timer function - periodic check for new/closed trades & orders     |
//+------------------------------------------------------------------+
void OnTimer()
{
   static int tick_counter = 0;
   tick_counter++;

   // --- Positions ---
   CheckForNewTrades();
   CheckForClosedTrades();
   CheckForModifiedTrades();
   
   // --- Pending Orders ---
   CheckForNewOrders();
   CheckForDeletedOrders();
   CheckForModifiedOrders();
   
   // --- Dashboard Telemetry (every 10 ticks = 5 seconds) ---
   if(tick_counter >= 10)
   {
      SyncMasterStateToBackend();
      tick_counter = 0;
   }
}

//+------------------------------------------------------------------+
//| Trade transaction event - real-time detection                       |
//+------------------------------------------------------------------+
void OnTradeTransaction(const MqlTradeTransaction &trans,
                        const MqlTradeRequest &request,
                        const MqlTradeResult &result)
{
   // Detect deal additions (new trades opened or closed)
   if(trans.type == TRADE_TRANSACTION_DEAL_ADD)
   {
      Sleep(200);
      CheckForNewTrades();
      CheckForClosedTrades();
   }
   
   // Detect position modifications (SL/TP changes)
   if(trans.type == TRADE_TRANSACTION_POSITION)
   {
      Sleep(200);
      CheckForModifiedTrades();
   }
   
   // Detect new pending orders or order modifications
   if(trans.type == TRADE_TRANSACTION_ORDER_ADD ||
      trans.type == TRADE_TRANSACTION_ORDER_UPDATE ||
      trans.type == TRADE_TRANSACTION_ORDER_DELETE)
   {
      Sleep(200);
      CheckForNewOrders();
      CheckForDeletedOrders();
      CheckForModifiedOrders();
   }
}

// =====================================================================
// ==================== POSITION MANAGEMENT ============================
// =====================================================================

//+------------------------------------------------------------------+
//| Sync existing open positions on EA startup                          |
//+------------------------------------------------------------------+
void SyncExistingPositions()
{
   for(int i = 0; i < PositionsTotal(); i++)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket > 0)
      {
         if(!IsTicketSent(ticket))
         {
            BroadcastTradeOpen(ticket);
         }
      }
   }
   Print("[M] Loaded: ", ArraySize(g_sent_positions), " active.");
}

//+------------------------------------------------------------------+
//| Check for newly opened trades                                       |
//+------------------------------------------------------------------+
void CheckForNewTrades()
{
   for(int i = 0; i < PositionsTotal(); i++)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket > 0 && !IsTicketSent(ticket))
      {
         BroadcastTradeOpen(ticket);
      }
   }
}

//+------------------------------------------------------------------+
//| Check for closed trades (ticket was sent but no longer open)        |
//+------------------------------------------------------------------+
void CheckForClosedTrades()
{
   for(int i = ArraySize(g_sent_positions) - 1; i >= 0; i--)
   {
      if(!PositionSelectByTicket(g_sent_positions[i].ticket))
      {
         // Verify if the broker simply swapped the ticket due to partial close.
         // If a position with the same identifier still exists, DO NOT broadcast a Close.
         bool identifier_still_alive = false;
         for(int j = 0; j < PositionsTotal(); j++)
         {
            ulong current_ticket = PositionGetTicket(j);
            if(PositionGetInteger(POSITION_IDENTIFIER) == g_sent_positions[i].identifier)
            {
               identifier_still_alive = true;
               break;
            }
         }
         
         if(!identifier_still_alive)
         {
            BroadcastTradeClose(g_sent_positions[i].identifier);
         }
         
         RemoveTicket(i);
      }
   }
}

//+------------------------------------------------------------------+
//| Check for modified trades (SL/TP changes)                           |
//+------------------------------------------------------------------+
void CheckForModifiedTrades()
{
   static double saved_sl[];
   static double saved_tp[];
   static double saved_vol[];
   
   if(ArraySize(saved_sl) != ArraySize(g_sent_positions))
   {
      ArrayResize(saved_sl, ArraySize(g_sent_positions));
      ArrayResize(saved_tp, ArraySize(g_sent_positions));
      ArrayResize(saved_vol, ArraySize(g_sent_positions));
      for(int i = 0; i < ArraySize(g_sent_positions); i++)
      {
         if(PositionSelectByTicket(g_sent_positions[i].ticket))
         {
            saved_sl[i]  = PositionGetDouble(POSITION_SL);
            saved_tp[i]  = PositionGetDouble(POSITION_TP);
            saved_vol[i] = PositionGetDouble(POSITION_VOLUME);
         }
      }
      return;
   }
   
   for(int i = 0; i < ArraySize(g_sent_positions); i++)
   {
      if(PositionSelectByTicket(g_sent_positions[i].ticket))
      {
         double current_sl  = PositionGetDouble(POSITION_SL);
         double current_tp  = PositionGetDouble(POSITION_TP);
         double current_vol = PositionGetDouble(POSITION_VOLUME);
         
         if(MathAbs(current_sl - saved_sl[i]) > _Point || 
            MathAbs(current_tp - saved_tp[i]) > _Point ||
            MathAbs(current_vol - saved_vol[i]) > 0.001)
         {
            BroadcastTradeModify(g_sent_positions[i].identifier, current_sl, current_tp, current_vol);
            saved_sl[i]  = current_sl;
            saved_tp[i]  = current_tp;
            saved_vol[i] = current_vol;
         }
      }
   }
}

//+------------------------------------------------------------------+
//| Broadcast a new trade open to the API                               |
//+------------------------------------------------------------------+
// A TICKET IS 64-BIT AND MQL5's %d IS NOT.
//
// StringFormat("%d", identifier) formats a 32-BIT int. A live MT5 position
// identifier is a long -- 152472628953 on this account -- and %d wrapped it to
// -2146193703, which the API stored and served to every slave. Trade_S then
// dropped it on `master_ticket > 0` and copied nothing, silently, for six
// trades in a row: the routing decisions all said `copy`, all said `delivered`,
// and not one position was opened. Every ticket on the wire is %I64d.
void BroadcastTradeOpen(ulong ticket)
{
   if(!PositionSelectByTicket(ticket))
      return;
   
   string symbol    = PositionGetString(POSITION_SYMBOL);
   int    type      = (int)PositionGetInteger(POSITION_TYPE);
   double lots      = PositionGetDouble(POSITION_VOLUME);
   double price     = PositionGetDouble(POSITION_PRICE_OPEN);
   double sl        = PositionGetDouble(POSITION_SL);
   double tp        = PositionGetDouble(POSITION_TP);
   long   identifier= PositionGetInteger(POSITION_IDENTIFIER);
   
   string json = StringFormat(
      "{\"master_ticket\":%I64d,\"symbol\":\"%s\",\"order_type\":%d,\"lot_size\":%.2f,\"open_price\":%.5f,\"sl\":%.5f,\"tp\":%.5f}",
      identifier, symbol, type, lots, price, sl, tp
   );
   
   string url = API_URL + "/trades/open";
   
   if(SendHTTPPost(url, json))
   {
      AddTicket(ticket, identifier);
      Print("[M] +", symbol, " ", (type == 0 ? "B" : "S"),
            " ", lots, " @ ", price);
   }
   else
   {
      Print("[M] ERR: +open #", ticket);
   }
}

//+------------------------------------------------------------------+
//| Broadcast a trade close to the API                                  |
//+------------------------------------------------------------------+
void BroadcastTradeClose(long identifier)
{
   string json = StringFormat("{\"master_ticket\":%I64d}", identifier);
   string url  = API_URL + "/trades/close";
   
   if(SendHTTPPost(url, json))
   {
      Print("[M] -closed ID: ", identifier);
   }
   else
   {
      Print("[M] ERR: -close ID: ", identifier);
   }
}

//+------------------------------------------------------------------+
//| Broadcast a trade modification (SL/TP change) to the API            |
//+------------------------------------------------------------------+
void BroadcastTradeModify(long identifier, double sl, double tp, double volume)
{
   string json = StringFormat(
      "{\"master_ticket\":%I64d,\"sl\":%.5f,\"tp\":%.5f,\"lot_size\":%.2f}",
      identifier, sl, tp, volume
   );
   string url = API_URL + "/trades/modify";
   
   if(SendHTTPPost(url, json))
   {
      Print("[M] ~mod ID: ", identifier, " sl=", sl, " tp=", tp);
   }
   else
   {
      Print("[M] ERR: ~mod ID: ", identifier);
   }
}

// =====================================================================
// =================== PENDING ORDER MANAGEMENT ========================
// =====================================================================

//+------------------------------------------------------------------+
//| Sync existing pending orders on EA startup                          |
//+------------------------------------------------------------------+
void SyncExistingOrders()
{
   for(int i = 0; i < OrdersTotal(); i++)
   {
      ulong ticket = OrderGetTicket(i);
      if(ticket > 0)
      {
         int type = (int)OrderGetInteger(ORDER_TYPE);
         // Only PENDING orders, not market ones. 2..7, because the two STOP
         // LIMIT types are 6 and 7 -- stopping at 5 meant the master saw a
         // stop-limit order, said nothing about it, and the fleet copied
         // nothing while looking perfectly healthy.
         if(type >= ORDER_TYPE_BUY_LIMIT && type <= ORDER_TYPE_SELL_STOP_LIMIT)
         {
            if(!IsOrderSent(ticket))
            {
               BroadcastOrderPlace(ticket);
            }
         }
      }
   }
   Print("[M] Loaded: ", ArraySize(g_sent_orders), " pending.");
}

//+------------------------------------------------------------------+
//| Check for newly placed pending orders                               |
//+------------------------------------------------------------------+
void CheckForNewOrders()
{
   for(int i = 0; i < OrdersTotal(); i++)
   {
      ulong ticket = OrderGetTicket(i);
      if(ticket > 0)
      {
         int type = (int)OrderGetInteger(ORDER_TYPE);
         if(type >= ORDER_TYPE_BUY_LIMIT && type <= ORDER_TYPE_SELL_STOP_LIMIT)
         {
            if(!IsOrderSent(ticket))
            {
               BroadcastOrderPlace(ticket);
            }
         }
      }
   }
}

//+------------------------------------------------------------------+
//| Check for deleted pending orders                                    |
//+------------------------------------------------------------------+
void CheckForDeletedOrders()
{
   for(int i = ArraySize(g_sent_orders) - 1; i >= 0; i--)
   {
      bool still_exists = false;
      for(int j = 0; j < OrdersTotal(); j++)
      {
         if(OrderGetTicket(j) == (ulong)g_sent_orders[i])
         {
            still_exists = true;
            break;
         }
      }
      
      if(!still_exists)
      {
         bool triggered = false;
         for(int k = 0; k < PositionsTotal(); k++)
         {
            ulong pos_ticket = PositionGetTicket(k);
            if(PositionGetInteger(POSITION_IDENTIFIER) == (long)g_sent_orders[i])
            {
               triggered = true;
               break;
            }
         }
         
         if(triggered)
         {
            string json = StringFormat("{\"master_ticket\":%I64d}", g_sent_orders[i]);
            string url  = API_URL + "/orders/triggered";
            SendHTTPPost(url, json);
            Print("[M] >hit #", g_sent_orders[i]);
            RemoveOrder(i);
         }
         else
         {
            BroadcastOrderDelete(g_sent_orders[i]);
            RemoveOrder(i);
         }
      }
   }
}

// Deleted CheckForTriggeredOrders() since it's now handled by CheckForDeletedOrders

//+------------------------------------------------------------------+
//| Check for modified pending orders (price/SL/TP)                     |
//+------------------------------------------------------------------+
void CheckForModifiedOrders()
{
   for(int i = 0; i < ArraySize(g_sent_orders); i++)
   {
      for(int j = 0; j < OrdersTotal(); j++)
      {
         ulong ticket = OrderGetTicket(j);
         if(ticket == (ulong)g_sent_orders[i])
         {
            double current_price = OrderGetDouble(ORDER_PRICE_OPEN);
            double current_sl    = OrderGetDouble(ORDER_SL);
            double current_tp    = OrderGetDouble(ORDER_TP);
            // Dragging a stop-limit order moves BOTH prices, and often only
            // this one. Left out of the comparison, a master who repriced the
            // entry would broadcast nothing and the fleet would keep an order
            // resting at a price the master had abandoned.
            double current_slim  = OrderGetDouble(ORDER_PRICE_STOPLIMIT);
            
            if(MathAbs(current_price - g_order_prices[i]) > _Point ||
               MathAbs(current_sl - g_order_sl[i]) > _Point ||
               MathAbs(current_tp - g_order_tp[i]) > _Point ||
               MathAbs(current_slim - g_order_stoplimit[i]) > _Point)
            {
               BroadcastOrderModify(g_sent_orders[i], current_price, current_sl,
                                    current_tp, current_slim);
               g_order_prices[i]    = current_price;
               g_order_sl[i]        = current_sl;
               g_order_tp[i]        = current_tp;
               g_order_stoplimit[i] = current_slim;
            }
            break;
         }
      }
   }
}

//+------------------------------------------------------------------+
//| Broadcast a new pending order to the API                            |
//+------------------------------------------------------------------+
void BroadcastOrderPlace(ulong ticket)
{
   if(!OrderSelect(ticket))
      return;
   
   string symbol = OrderGetString(ORDER_SYMBOL);
   int    type   = (int)OrderGetInteger(ORDER_TYPE);
   double lots   = OrderGetDouble(ORDER_VOLUME_CURRENT);
   double price  = OrderGetDouble(ORDER_PRICE_OPEN);
   double sl     = OrderGetDouble(ORDER_SL);
   double tp     = OrderGetDouble(ORDER_TP);
   // A STOP LIMIT is ARMED at `price` and ENTERS at this one. Zero for every
   // other type, which is what MT5 reports, so it is always safe to send.
   // Without it the slave has nothing to place the limit at -- which is why
   // these orders could not be copied at all rather than copied badly.
   double stoplimit = OrderGetDouble(ORDER_PRICE_STOPLIMIT);
   
   string json = StringFormat(
      "{\"master_ticket\":%I64d,\"symbol\":\"%s\",\"order_type\":%d,\"lot_size\":%.2f,\"price\":%.5f,\"sl\":%.5f,\"tp\":%.5f,\"stoplimit\":%.5f}",
      ticket, symbol, type, lots, price, sl, tp, stoplimit
   );
   
   string url = API_URL + "/orders/place";
   
   if(SendHTTPPost(url, json))
   {
      AddOrder(ticket, price, sl, tp, stoplimit);
      
      string type_name = "";
      if(type == ORDER_TYPE_BUY_LIMIT)             type_name = "BUY LIMIT";
      else if(type == ORDER_TYPE_SELL_LIMIT)       type_name = "SELL LIMIT";
      else if(type == ORDER_TYPE_BUY_STOP)         type_name = "BUY STOP";
      else if(type == ORDER_TYPE_SELL_STOP)        type_name = "SELL STOP";
      else if(type == ORDER_TYPE_BUY_STOP_LIMIT)   type_name = "BUY STOP LIMIT";
      else if(type == ORDER_TYPE_SELL_STOP_LIMIT)  type_name = "SELL STOP LIMIT";
      else                                         type_name = "TYPE " + IntegerToString(type);
      
      Print("[M] +pnd ", symbol, " ", type_name, " ", lots, " @ ", price,
            (stoplimit > 0 ? " -> limit " + DoubleToString(stoplimit, _Digits) : ""));
   }
   else
   {
      Print("[M] ERR: +pnd #", ticket);
   }
}

//+------------------------------------------------------------------+
//| Broadcast a pending order deletion to the API                       |
//+------------------------------------------------------------------+
void BroadcastOrderDelete(long ticket)
{
   string json = StringFormat("{\"master_ticket\":%I64d}", ticket);
   string url  = API_URL + "/orders/delete";
   
   if(SendHTTPPost(url, json))
   {
      Print("[M] -pnd");
   }
   else
   {
      Print("[M] ERR: -pnd #", ticket);
   }
}

//+------------------------------------------------------------------+
//| Broadcast a pending order modification to the API                   |
//+------------------------------------------------------------------+
void BroadcastOrderModify(long ticket, double price, double sl, double tp,
                          double stoplimit)
{
   string json = StringFormat(
      "{\"master_ticket\":%I64d,\"price\":%.5f,\"sl\":%.5f,\"tp\":%.5f,\"stoplimit\":%.5f}",
      ticket, price, sl, tp, stoplimit
   );
   string url = API_URL + "/orders/modify";
   
   if(SendHTTPPost(url, json))
   {
      Print("[M] ~pnd p=", price, " sl=", sl, " tp=", tp,
            (stoplimit > 0 ? " limit=" + DoubleToString(stoplimit, _Digits) : ""));
   }
   else
   {
      Print("[M] ERR: ~pnd #", ticket);
   }
}

// =====================================================================
// ======================== HTTP UTILITIES ==============================
// =====================================================================

//+------------------------------------------------------------------+
//| Request headers.                                                     |
//|                                                                      |
//| X-API-Key IS authentication, and the master needs it where the        |
//| slaves do not: this terminal is off the VPS, so these posts cross     |
//| the public internet and an unauthenticated /trades/open would let     |
//| anyone open positions on five funded accounts.                        |
//|                                                                      |
//| X-Node-Id is IDENTITY: what the signal is attributed to in the        |
//| audit trail.                                                          |
//+------------------------------------------------------------------+
string AuthHeader()
{
   string headers = "Content-Type: application/json\r\n";
   headers += "X-Node-Id: " + MASTER_ID + "\r\n";
   if(StringLen(MASTER_KEY) > 0)
      headers += "X-API-Key: " + MASTER_KEY + "\r\n";
   return headers;
}

//+------------------------------------------------------------------+
//| Send HTTP POST request with JSON body                               |
//+------------------------------------------------------------------+
bool SendHTTPPost(string url, string json_body)
{
   for(int attempt = 0; attempt < RETRY_ATTEMPTS; attempt++)
   {
      char   post_data[];
      char   result_data[];
      string result_headers;
      string headers = AuthHeader();

      StringToCharArray(json_body, post_data, 0, StringLen(json_body));

      int timeout = 5000;
      int res = WebRequest("POST", url, headers, timeout, post_data, result_data, result_headers);

      if(res == 200)
         return true;

      if(res == 401 || res == 403)
      {
         // 401: the key is wrong or missing. 403: Caddy refused the path, which
         // means this URL is one of the loopback-only slave endpoints. Neither
         // is fixed by retrying, and retrying a rejected post three times only
         // delays the next trade.
         Print("[M] REFUSED (HTTP ", res, ") ", url, ". ",
               (res == 401
                  ? "MASTER_KEY must be TRADESYNC_MASTER_KEY from the server's tradesync.env."
                  : "That path is loopback-only. The master posts to /trades/*, /orders/* and /master/sync."));
         return false;
      }

      if(res == -1)
      {
         int err = GetLastError();
         Print("[M] Net err: ", err, " | ", url, " | try: ", attempt + 1);
         
         if(err == 4060)
         {
            Print("[M] URL blocked. Whitelist: ", API_URL);
            return false;
         }
      }
      else
      {
         string response = CharArrayToString(result_data);
         Print("[M] HTTP ", res, " | ", response, " | try: ", attempt + 1);
      }
      
       if(attempt < RETRY_ATTEMPTS - 1)
          Sleep(RETRY_DELAY_MS);
    }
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
   string headers = AuthHeader();

   StringToCharArray(json_body, post_data, 0, StringLen(json_body));
   WebRequest("POST", url, headers, 1000, post_data, result_data, result_headers);
}

//+------------------------------------------------------------------+
//| Sync complete master account state and live trades to dashboard    |
//+------------------------------------------------------------------+
void SyncMasterStateToBackend()
{
   double balance = AccountInfoDouble(ACCOUNT_BALANCE);
   double equity  = AccountInfoDouble(ACCOUNT_EQUITY);
   double margin  = AccountInfoDouble(ACCOUNT_MARGIN_LEVEL);
   string broker  = AccountInfoString(ACCOUNT_COMPANY);
   
   string json = "{";
   json += "\"master_id\":\"" + MASTER_ID + "\",";
   json += "\"account\":{";
   json += "\"broker\":\"" + broker + "\",";
   // 0 = "I do not know", and the server keeps whatever it already had. The
   // master's starting balance is a demo's starting balance: it is telemetry,
   // not a figure anything is measured against.
   json += "\"initial_balance\":0,";
   json += "\"balance\":" + DoubleToString(balance, 2) + ",";
   json += "\"equity\":" + DoubleToString(equity, 2) + ",";
   json += "\"margin_level\":" + DoubleToString(margin, 2);
   json += "},";
   json += "\"trades\":[";
   
   bool first = true;
   
   // Open Positions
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
         long identifier = PositionGetInteger(POSITION_IDENTIFIER);
         
         if(!first) json += ",";
         
         json += "{";
         json += "\"ticket\":" + IntegerToString(identifier) + ",";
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
   
   // Pending Orders
   for(int i = 0; i < OrdersTotal(); i++)
   {
      ulong ticket = OrderGetTicket(i);
      if(ticket > 0)
      {
         int type = (int)OrderGetInteger(ORDER_TYPE);
         if(type >= ORDER_TYPE_BUY_LIMIT && type <= ORDER_TYPE_SELL_STOP_LIMIT)
         {
            string symbol = OrderGetString(ORDER_SYMBOL);
            double vol    = OrderGetDouble(ORDER_VOLUME_CURRENT);
            double price  = OrderGetDouble(ORDER_PRICE_OPEN);
            double sl     = OrderGetDouble(ORDER_SL);
            double tp     = OrderGetDouble(ORDER_TP);
            double slim   = OrderGetDouble(ORDER_PRICE_STOPLIMIT);
            
            if(!first) json += ",";
            
            json += "{";
            json += "\"ticket\":" + IntegerToString(ticket) + ",";
            json += "\"symbol\":\"" + symbol + "\",";
            json += "\"type\":" + IntegerToString(type) + ",";
            json += "\"volume\":" + DoubleToString(vol, 2) + ",";
            json += "\"price\":" + DoubleToString(price, 5) + ",";
            json += "\"sl\":" + DoubleToString(sl, 5) + ",";
            json += "\"tp\":" + DoubleToString(tp, 5) + ",";
            json += "\"stoplimit\":" + DoubleToString(slim, 5) + ",";
            json += "\"profit\":0.0";
            json += "}";
            first = false;
         }
      }
   }
   
   json += "]}";
   
   string url = API_URL + "/master/sync";
   SendTelemetryHTTPPost(url, json);
}

// =====================================================================
// ================== TICKET/ORDER MANAGEMENT ==========================
// =====================================================================

//--- Position ticket tracking
bool IsTicketSent(ulong ticket)
{
   for(int i = 0; i < ArraySize(g_sent_positions); i++)
   {
      if(g_sent_positions[i].ticket == ticket)
         return true;
   }
   return false;
}

void AddTicket(ulong ticket, long identifier)
{
   int size = ArraySize(g_sent_positions);
   ArrayResize(g_sent_positions, size + 1);
   g_sent_positions[size].ticket = (ulong)ticket;
   g_sent_positions[size].identifier = identifier;
}

void RemoveTicket(int index)
{
   int size = ArraySize(g_sent_positions);
   for(int i = index; i < size - 1; i++)
      g_sent_positions[i] = g_sent_positions[i + 1];
   ArrayResize(g_sent_positions, size - 1);
}

//--- Pending order ticket tracking
bool IsOrderSent(ulong ticket)
{
   for(int i = 0; i < ArraySize(g_sent_orders); i++)
   {
      if(g_sent_orders[i] == (long)ticket)
         return true;
   }
   return false;
}

void AddOrder(ulong ticket, double price, double sl, double tp, double stoplimit)
{
   int size = ArraySize(g_sent_orders);
   ArrayResize(g_sent_orders, size + 1);
   ArrayResize(g_order_prices, size + 1);
   ArrayResize(g_order_sl, size + 1);
   ArrayResize(g_order_tp, size + 1);
   ArrayResize(g_order_stoplimit, size + 1);
   g_sent_orders[size]     = (long)ticket;
   g_order_prices[size]    = price;
   g_order_sl[size]        = sl;
   g_order_tp[size]        = tp;
   g_order_stoplimit[size] = stoplimit;
}

void RemoveOrder(int index)
{
   int size = ArraySize(g_sent_orders);
   for(int i = index; i < size - 1; i++)
   {
      g_sent_orders[i]     = g_sent_orders[i + 1];
      g_order_prices[i]    = g_order_prices[i + 1];
      g_order_sl[i]        = g_order_sl[i + 1];
      g_order_tp[i]        = g_order_tp[i + 1];
      g_order_stoplimit[i] = g_order_stoplimit[i + 1];
   }
   ArrayResize(g_sent_orders, size - 1);
   ArrayResize(g_order_prices, size - 1);
   ArrayResize(g_order_sl, size - 1);
   ArrayResize(g_order_tp, size - 1);
   ArrayResize(g_order_stoplimit, size - 1);
}

//+------------------------------------------------------------------+
//| OnTick - not used but required                                      |
//+------------------------------------------------------------------+
void OnTick()
{
   // All logic handled by OnTimer and OnTradeTransaction
}
//+------------------------------------------------------------------+
