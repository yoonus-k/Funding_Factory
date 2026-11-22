//+------------------------------------------------------------------+
//|                                              PortfolioConfig.mqh |
//|  Config structs mirroring docs/reference/Prop_Firm_Hedge_Master_Model.xlsx |
//|  FIRM_CONFIG / PHASE_CONFIG / STRATEGY / EXECUTION_COSTS /       |
//|  PAYOUT_RULES, field-for-field. DefaultPortfolioConfig() returns |
//|  the workbook's shipped default values (as read 2026-09-25) so   |
//|  the validation script and the live EA start from the same       |
//|  numbers the spreadsheet was reviewed against.                   |
//+------------------------------------------------------------------+
#ifndef PROP_HEDGE_PORTFOLIO_CONFIG_MQH
#define PROP_HEDGE_PORTFOLIO_CONFIG_MQH

#define PH_MAX_STAGES 6

enum ENUM_PH_PHASE
  {
   PH_PHASE_1 = 0,   // PHASE_CONFIG row 1 — "Phase 1" evaluation
   PH_PHASE_2 = 1,   // PHASE_CONFIG row 2 — "Phase 2" evaluation
   PH_PHASE_FUNDED = 2, // PHASE_CONFIG row 3 — "Funded"
   PH_PHASE_4 = 3,
   PH_PHASE_5 = 4,
   PH_PHASE_6 = 5,
   PH_PHASE_NONE = -1
  };

enum ENUM_PH_STATUS
  {
   PH_STATUS_ACTIVE,     // still trading this stage
   PH_STATUS_FAILED,     // blown — cumulative loss reached the stage's max-loss %
   PH_STATUS_COMPLETED   // retired (no auto-retry / retry budget exhausted)
  };

//--- Reason.PAID/BLOWN/PHASE_PASSED/DAILY_LOSS/RETRY_PURCHASED — vocabulary
//    borrowed from tradesync/models/enums.py Reason class, so the
//    two sibling projects' event logs read the same way.
enum ENUM_PH_REASON
  {
   PH_REASON_SPAWNED,
   PH_REASON_PHASE_PASSED,
   PH_REASON_BLOWN,
   PH_REASON_DAILY_LOSS,
   PH_REASON_PAID,
   PH_REASON_RETRY_PURCHASED,
   PH_REASON_FUNDED_ACTIVATED, // entered Funded - starts the payout waiting period
   PH_REASON_GRADUATED,        // first payout banked -> account retired from the sim, traded externally from here
   PH_REASON_TRADE,            // one applied trade, with its hedge P&L
   PH_REASON_INSOLVENT         // pooled bankroll went negative - nothing after this is fundable
  };

//--- PHASE_CONFIG sheet, one row per stage. Target/MLL/DLL/tradesToFailTarget
//    are the TRUE inputs (from Prop_hedge.xlsx: Target, MLL, DLL, and the
//    implicit "/3" "/3" "/5" divisor in its Risk%/Trade row) — riskPct and rr
//    are DERIVED, never entered directly (see ResolveStages()).
struct SPhStageConfig
  {
   bool   active;
   string name;
   double targetPct;         // Target — Profit Target %
   double maxLossPct;        // MLL — Max Loss Limit %
   double dailyLossPct;      // DLL — Daily Loss Limit %, halts THIS account for the rest of the calendar day
   int    tradesToFailTarget;// N — full losses at riskPct that reach maxLossPct (3/3/5 in the sheet)
   int    minTradingDays;
   double splitPct;          // Profit Split % (0 = use STRATEGY.defaultProfitSplit)
   bool   payoutEligible;
   //--- derived by ResolveStages() — never set directly
   double riskPct;           // = maxLossPct / tradesToFailTarget (exact — no rounding gap)
   double rr;                // = targetPct / riskPct — logging/traceability only, not used in any check
   int    lossesToMaxLoss;   // = tradesToFailTarget (kept as its own field for readability at call sites)
  };

//--- FIRM_CONFIG sheet (fields the simulation logic actually consumes;
//    the workbook's remaining rule flags — news/weekend/EA/copy-trading/
//    overnight/mandatory-SL — are informational guardrails for a live bot,
//    not simulated here). Daily-loss is now per-STAGE (SPhStageConfig.dailyLossPct,
//    from Prop_hedge.xlsx) rather than a single firm-wide flag.
struct SPhFirmConfig
  {
   string firmName;
   string programName;
   double accountSize;      // B6 — nominal challenge account size
   double challengeFee;     // B7 — initial sunk cost
  };

//--- STRATEGY sheet. The daily circuit breaker (old B5, a discrete "N full
//    losses per day" counter) is superseded by Prop_hedge.xlsx's per-stage
//    %-based DLL (SPhStageConfig.dailyLossPct) — removed from here.
struct SPhStrategyConfig
  {
   double recoveryCoverage;         // B4 — % of sunk cost the hedge should recover
   double retryFee;                 // B6 — cost of a fresh attempt after failing
   bool   includeRetryFeeInRecovery;// B7
   double hedgeEfficiency;          // B8 — realized/theoretical hedge P&L
   double safetyBuffer;             // B9 — extra recovery cushion
   double fundedProfitObjective;    // B10 — Funded stage's actual target (overrides PHASE_CONFIG!D for Funded)
   double defaultProfitSplit;       // B11 — used if a stage's splitPct is 0
   double startingHedgeCapital;     // B12
   double maxHedgeCapitalUtilization; // B13 — warning threshold
   double taxWithdrawalFriction;    // B14 — haircut on reward withdrawal

   //--- How much of the sunk cost the hedge actually insures. 1.0 = the
   //    workbook's full cover (a blow-up costs $0, a pass costs the full
   //    premium); 0.0 = no hedge at all (a blow-up costs the fee, a pass
   //    earns the whole payout). Everything between is LINEAR in both
   //    directions, because K scales linearly and every hedge payoff is
   //    linear in K — so this one dial trades expected profit against
   //    ruin risk with no other side effects. See the HEDGE EFFECTIVENESS
   //    block in the report, which measures where the trade-off sits for
   //    the run that just finished.
   double hedgeRatio;

   //--- Size K so that a FAILURE returns the sunk cost NET of the hedge's
   //    own spread/slippage/commission, rather than gross of it:
   //        K = sunk / (MLL% - Lambda)   instead of   sunk / MLL%
   //    Lambda is measured live (CHedgeFriction). With zero execution costs
   //    this is a no-op and the workbook's 60/108/162 come back exactly.
   bool   costAwareHedgeSizing;
  };

//--- What the hedge actually bought, measured against the counterfactual of
//    not hedging at all. Filled at the end of the run and written to the
//    Summary sheet, so every run answers "was the insurance worth it?" with
//    its own numbers rather than an assumption.
struct SPhEffectiveness
  {
   double hedgedNet;          // fees + payouts + hedge P&L (incl. execution cost)
   double unhedgedNet;        // fees + payouts only
   double unhedgedMin;        // bankroll low point with no hedge
   double unhedgedMaxDD;
   int    nBlown;
   int    nGraduated;
   double meanBlownHedged;    // per-lineage settlement, hedged
   double meanGradHedged;
   double meanBlownUnhedged;  // = -fee
   double meanGradUnhedged;   // = -fee + payout net
   double lambdaMean;         // measured friction per hedge round turn
   int    lambdaSamples;
  };

//--- Hedge execution costs. Everything here is PER LOT: the hedge's lot size
//    is not fixed, it is derived per trade from Hedge/Trade and that trade's
//    stop distance (see PortfolioManager::OnTradeClosed), so charging a flat
//    per-trade figure would be wrong by whatever the real size happened to be.
struct SPhExecCostConfig
  {
   double spreadPoints;        // raw spread crossed once per round turn
   double slippagePerSide;     // points lost to slippage, charged on entry AND exit
   double commissionRoundTurn; // $ per lot, both sides (Exness Raw Spread style)
   double pointValue;          // $ per point per lot (XAUUSD 1 lot, point 0.01 -> 1.0)
   double swapPerTrade;        // $ per hedge round turn, financing
   double otherFixedCost;      // $ per hedge round turn, anything else
   double hedgePnlTaxFeePct;   // haircut on positive hedge P&L
   double fxConversionCostPct;
   //--- derived by ResolveExecCost()
   double costPerLotRoundTurn; // spread + 2x slippage + commission, per lot
   double fixedCostPerTrade;   // swap + other, independent of size
  };

//--- PAYOUT_RULES sheet
struct SPhPayoutConfig
  {
   int firstPayoutDelayDays;        // B4
   int subsequentPayoutCycleDays;   // B5
  };

//--- Simulator-only knobs (not in the workbook). Challenge attempts are
//    SEQUENTIAL, not concurrent: exactly one CFirmAccount lineage is ever
//    ACTIVE at a time (whether it's evaluating or already Funded). The
//    moment it fails — at any phase, Funded included — a fresh Phase-1
//    attempt spawns immediately; this repeats for the whole backtest.
struct SPhSimConfig
  {
   bool autoRetryAfterFail;   // spawn a fresh Phase-1 attempt when one blows
   int  maxRetries;           // 0 = unlimited
   bool logEveryTrade;        // one report row per applied trade, with its hedge P&L
  };

struct SPortfolioConfig
  {
   SPhFirmConfig     firm;
   SPhStageConfig    stages[PH_MAX_STAGES];
   SPhStrategyConfig strategy;
   SPhExecCostConfig exec;
   SPhPayoutConfig   payout;
   SPhSimConfig       sim;
  };

//--- per-LOT round-turn cost: spread crossed once, slippage on both sides,
//    commission both sides. Multiplied by each trade's actual hedge lots.
void ResolveExecCost(SPhExecCostConfig &e)
  {
   e.costPerLotRoundTurn = e.spreadPoints*e.pointValue
                         + e.slippagePerSide*2.0*e.pointValue
                         + e.commissionRoundTurn;
   e.fixedCostPerTrade   = e.swapPerTrade + e.otherFixedCost;
  }

//--- Populates stages[], resolving the Funded-stage target-% special case
//    (IF(name="Funded", STRATEGY!fundedProfitObjective, PHASE_CONFIG!targetPct))
//    and deriving riskPct/rr/lossesToMaxLoss from the true inputs
//    (maxLossPct, tradesToFailTarget) so downstream code never re-derives
//    them and there is no rounding gap between "N losses" and "N*riskPct".
void ResolveStages(SPortfolioConfig &cfg)
  {
   for(int i=0;i<PH_MAX_STAGES;i++)
     {
      SPhStageConfig stage=cfg.stages[i];
      if(i==(int)PH_PHASE_FUNDED)
         stage.targetPct=cfg.strategy.fundedProfitObjective;
      if(stage.splitPct<=0)
         stage.splitPct=cfg.strategy.defaultProfitSplit;
      int n=MathMax(1,stage.tradesToFailTarget);
      stage.riskPct=stage.maxLossPct/n;
      stage.rr=(stage.riskPct>0)?stage.targetPct/stage.riskPct:0.0;
      stage.lossesToMaxLoss=n;
      // Self-imposed daily rule: ONE full loss and the day is over. That is
      // exactly riskPct (3.3333% in the challenges, 2% funded), so it is
      // derived, never typed in - change tradesToFailTarget and it follows.
      // It is strictly tighter than the firm's own 5% DLL, so the firm rule
      // can never bind first and is not modelled separately.
      stage.dailyLossPct=stage.riskPct;
      cfg.stages[i]=stage;
     }
  }

//--- Workbook defaults (FundedNext Stellar 2-Step, as reviewed 2026-09-25)
SPortfolioConfig DefaultPortfolioConfig()
  {
   SPortfolioConfig cfg;

   cfg.firm.firmName="FundedNext";
   cfg.firm.programName="Stellar 2-Step";
   cfg.firm.accountSize=100000.0;
   cfg.firm.challengeFee=600.0;

   for(int i=0;i<PH_MAX_STAGES;i++)
     {
      cfg.stages[i].active=false;
      cfg.stages[i].name="Stage "+IntegerToString(i+1);
      cfg.stages[i].targetPct=0.0;
      cfg.stages[i].maxLossPct=0.10;
      cfg.stages[i].dailyLossPct=0.05;
      cfg.stages[i].tradesToFailTarget=3;
      cfg.stages[i].minTradingDays=0;
      cfg.stages[i].splitPct=0.0;
      cfg.stages[i].payoutEligible=false;
      cfg.stages[i].riskPct=0.0;
      cfg.stages[i].rr=0.0;
      cfg.stages[i].lossesToMaxLoss=0;
     }

   // Prop_hedge.xlsx (D:\Users\yoonus\Desktop\Prop_hedge.xlsx), as reviewed:
   // Target/MLL/DLL/tradesToFailTarget are the true inputs; riskPct/rr are
   // derived by ResolveStages() — P1/P2 risk = 10/3 = 3.3333...%, Funded
   // risk = 10/5 = 2.0% (exact, no rounding gap).
   cfg.stages[PH_PHASE_1].active=true;
   cfg.stages[PH_PHASE_1].name="Phase 1";
   cfg.stages[PH_PHASE_1].targetPct=0.08;
   cfg.stages[PH_PHASE_1].maxLossPct=0.10;
   cfg.stages[PH_PHASE_1].dailyLossPct=0.05;
   cfg.stages[PH_PHASE_1].tradesToFailTarget=3;
   cfg.stages[PH_PHASE_1].minTradingDays=5;
   cfg.stages[PH_PHASE_1].payoutEligible=false;

   cfg.stages[PH_PHASE_2].active=true;
   cfg.stages[PH_PHASE_2].name="Phase 2";
   cfg.stages[PH_PHASE_2].targetPct=0.05;
   cfg.stages[PH_PHASE_2].maxLossPct=0.10;
   cfg.stages[PH_PHASE_2].dailyLossPct=0.05;
   cfg.stages[PH_PHASE_2].tradesToFailTarget=3;
   cfg.stages[PH_PHASE_2].minTradingDays=5;
   cfg.stages[PH_PHASE_2].payoutEligible=false;

   cfg.stages[PH_PHASE_FUNDED].active=true;
   cfg.stages[PH_PHASE_FUNDED].name="Funded";
   cfg.stages[PH_PHASE_FUNDED].targetPct=0.03; // overridden by ResolveStages() from strategy.fundedProfitObjective
   cfg.stages[PH_PHASE_FUNDED].maxLossPct=0.10;
   cfg.stages[PH_PHASE_FUNDED].dailyLossPct=0.05;
   cfg.stages[PH_PHASE_FUNDED].tradesToFailTarget=5;
   cfg.stages[PH_PHASE_FUNDED].minTradingDays=0;
   cfg.stages[PH_PHASE_FUNDED].splitPct=0.8;
   cfg.stages[PH_PHASE_FUNDED].payoutEligible=true;

   cfg.strategy.recoveryCoverage=1.0;
   cfg.strategy.retryFee=600.0;
   cfg.strategy.includeRetryFeeInRecovery=false;
   cfg.strategy.hedgeEfficiency=1.0;
   // Prop_hedge.xlsx sizes the hedge with NO safety buffer: Hedge/% is exactly
   // sunk/MLL%, so a full max-loss returns exactly the sunk cost. Any buffer
   // here over-sizes the hedge and makes every PASS more expensive than the
   // sheet says. Left as a knob, but neutral by default.
   cfg.strategy.safetyBuffer=0.0;
   cfg.strategy.fundedProfitObjective=0.03;
   cfg.strategy.defaultProfitSplit=0.8;
   cfg.strategy.startingHedgeCapital=3000.0;
   cfg.strategy.maxHedgeCapitalUtilization=0.7;
   // Full cover by default = the workbook's own model. Lower it only against
   // the measured trade-off in the report's HEDGE EFFECTIVENESS block.
   cfg.strategy.hedgeRatio=1.0;
   cfg.strategy.costAwareHedgeSizing=true;
   cfg.strategy.taxWithdrawalFriction=0.0;

   // Exness Raw Spread, XAUUSD. VERIFY THESE AGAINST YOUR OWN ACCOUNT -
   // commission and raw spread vary by instrument, region and account tier.
   // Defaults below are a realistic mid-range for gold on a raw-spread book:
   //   spread   0.15 in price = 15 points = $15 per lot, crossed once
   //   slippage 0.05 per side = 5 points  = $5 per lot per side
   //   commission $7 per lot round turn (~$3.5 per side)
   cfg.exec.spreadPoints=15.0;
   cfg.exec.slippagePerSide=5.0;
   cfg.exec.commissionRoundTurn=7.0;
   cfg.exec.pointValue=1.0;
   cfg.exec.swapPerTrade=0.0;
   cfg.exec.otherFixedCost=0.0;
   cfg.exec.hedgePnlTaxFeePct=0.0;
   cfg.exec.fxConversionCostPct=0.0;
   ResolveExecCost(cfg.exec);

   // Payout is treated as INSTANT: the moment the funded target is locked we
   // book the money (assuming the firm pays on its own payout date), retire
   // the account and roll the next challenge. Waiting 14 simulated days only
   // parked the cycle and, on a short run, meant no payout ever landed.
   cfg.payout.firstPayoutDelayDays=0;
   cfg.payout.subsequentPayoutCycleDays=0; // unused - an account graduates on its first payout

   cfg.sim.autoRetryAfterFail=true;
   cfg.sim.maxRetries=0;
   cfg.sim.logEveryTrade=true;

   ResolveStages(cfg);
   return(cfg);
  }

//--- next active stage index after 'from', or PH_PHASE_NONE if 'from' is the
//    last active stage (that stage is the terminal/payout-cycling stage)
int NextActiveStage(const SPortfolioConfig &cfg,const int from)
  {
   for(int i=from+1;i<PH_MAX_STAGES;i++)
      if(cfg.stages[i].active) return(i);
   return((int)PH_PHASE_NONE);
  }

#endif // PROP_HEDGE_PORTFOLIO_CONFIG_MQH
