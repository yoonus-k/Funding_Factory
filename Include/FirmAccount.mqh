//+------------------------------------------------------------------+
//|                                                  FirmAccount.mqh |
//|  One virtual prop-firm challenge attempt. Balance-floor/ceiling  |
//|  state machine (mirrors wwa_simulator's AccountState: balance    |
//|  compounds per trade, pass = balance >= start*(1+target%),       |
//|  blown = drawdown-from-stage-start >= stage max-loss%), plus the |
//|  MODEL-sheet recovery sizing (H/I/J/K) recomputed at every       |
//|  StartStage() from this account's own carried-forward sunk cost. |
//+------------------------------------------------------------------+
#ifndef PROP_HEDGE_FIRM_ACCOUNT_MQH
#define PROP_HEDGE_FIRM_ACCOUNT_MQH

#include "PortfolioConfig.mqh"

//--- whole-day bucket, ignores intraday session boundaries (documented
//    approximation — good enough for a daily-loss circuit breaker)
long PhDayIndex(const datetime t) { return((long)(t/86400)); }

class CFirmAccount
  {
private:
   int               m_id;
   int               m_retries;         // retries used by this lineage so far
   ENUM_PH_PHASE     m_phase;
   ENUM_PH_STATUS    m_status;

   double            m_balance;
   double            m_startingBalance;
   double            m_peakBalance;
   double            m_troughBalance;

   int               m_tradeCount;
   int               m_wins;
   int               m_losses;

   long              m_lastTradeDay;
   double            m_dayStartBalance; // balance snapshot at this calendar day's first trade
   bool              m_dailyHalt;

   double            m_accruedSunkCost; // fees + net hedge losses this lineage has cost so far -> next stage's H

   //--- MODEL!H..K, cached at StartStage() for this stage
   double            m_recoveryBase;      // cumulative sunk cost this stage must be able to recover
   double            m_requiredRecovery;  // above, after coverage/buffer
   double            m_recoveryPerLoss;   // Hedge/Trade  = Hedge/% x Risk%
   double            m_hedgePerPercent;   // Hedge/%      = requiredRecovery / MLL%
   double            m_hedgeUtilization;  // this stage's PASS cost / hedge capital
   double            m_stageTargetPct;    // cached at StartStage for PassHedgeCost()
   double            m_frictionAllowance; // Lambda actually used to size K this stage

   double            m_totalPayoutGross;
   double            m_totalPayoutNet;
   bool              m_reachedFundedOnce; // set when the account ENTERS Funded (P2 passed), not when it first hits the Funded target
   double            m_feePaid;           // fees this lineage paid
   double            m_hedgePnl;          // hedge $ this lineage's own trades produced
   double            m_stageHedgePnl;     // ...and just the CURRENT stage's, for AddPassHedgeCost()
   int               m_hedgeTrades;       // round turns this lineage made the hedge take
   double            m_hedgeExecCost;     // ...and what they cost in spread+slip+commission
   datetime          m_payoutEligibleAt;  // funded activation + firstPayoutDelayDays — the earliest a withdrawal can happen
   bool              m_hasLockedProfit;   // has hit the Funded target at least once, so there is profit to withdraw
   bool              m_payoutDone;        // the single payout has been banked; the account graduates on it

   datetime          m_spawnTime;
   datetime          m_stageStartTime;

public:
   void Init(const int id,const datetime spawnTime)
     {
      m_id=id; m_retries=0;
      m_phase=PH_PHASE_NONE; m_status=PH_STATUS_ACTIVE;
      m_balance=0; m_startingBalance=0; m_peakBalance=0; m_troughBalance=0;
      m_tradeCount=0; m_wins=0; m_losses=0;
      m_lastTradeDay=-1; m_dayStartBalance=0; m_dailyHalt=false;
      m_accruedSunkCost=0;
      m_recoveryBase=0; m_requiredRecovery=0; m_recoveryPerLoss=0;
      m_hedgePerPercent=0; m_hedgeUtilization=0; m_stageTargetPct=0;
      m_frictionAllowance=0;
      m_totalPayoutGross=0; m_totalPayoutNet=0; m_reachedFundedOnce=false;
      m_feePaid=0; m_hedgePnl=0; m_stageHedgePnl=0;
      m_hedgeTrades=0; m_hedgeExecCost=0;
      m_payoutEligibleAt=0; m_hasLockedProfit=false; m_payoutDone=false;
      m_spawnTime=spawnTime; m_stageStartTime=spawnTime;
     }

   //--- Hedge sizing, straight from Prop_hedge.xlsx rows 9-12:
   //
   //      Hedge/%     (row 10) = cumulative sunk cost / MLL%
   //      Hedge/Trade (row  9) = Hedge/% x Risk%
   //      PASS cost   (row 11) = Hedge/% x Target%
   //      FAIL gain   (row 12) = Hedge/% x MLL%   == the sunk cost exactly
   //
   //  That last line is the whole point of the structure: size the hedge so
   //  that losing the account's FULL max-loss returns precisely what has been
   //  sunk into it, making a blow-up cost $0 net. Everything else follows.
   //
   //  K is FROZEN for the life of the stage. It is recomputed ONLY here, on a
   //  genuine stage change, and only from the deterministic sunk-cost ledger
   //  (fee + previous stages' PASS costs - payouts received). It must never be
   //  re-derived from the hedge's own realised P&L: doing that makes the hedge
   //  re-size itself upward to chase losses it just took, which compounds
   //  geometrically (~+31%/cycle measured) and was what produced the
   //  -$76,717 "insurance cost" in the first run.
   //
   //  frictionPerUnitK (Lambda) is the hedge's OWN expected execution cost
   //  for this stage, per unit of K, in the same "percent points" units as
   //  MLL. Subtracting it from the denominator is what makes a FAILURE
   //  return the sunk cost NET of spread/slippage/commission instead of
   //  gross of it. Defaults to 0, which reproduces the workbook exactly and
   //  keeps every existing caller (and the validator) byte-identical.
   void StartStage(const ENUM_PH_PHASE phase,const SPortfolioConfig &cfg,
                   const double sunkCostCarried,const datetime t,
                   const double frictionPerUnitK=0.0)
     {
      m_phase=phase;
      m_status=PH_STATUS_ACTIVE;
      m_startingBalance=cfg.firm.accountSize;
      m_balance=m_startingBalance;
      m_peakBalance=m_balance;
      m_troughBalance=m_balance;
      m_lastTradeDay=-1; m_dayStartBalance=m_balance; m_dailyHalt=false;
      m_stageStartTime=t;
      m_stageHedgePnl=0;   // this stage's hedge cost starts from zero

      const SPhStageConfig stage=cfg.stages[phase];
      const SPhStrategyConfig strat=cfg.strategy;
      m_stageTargetPct=stage.targetPct;

      // Sunk cost floors at zero: once payouts have returned more than has
      // been sunk, there is nothing left to recover, so K becomes 0 and the
      // hedge simply stops trading. Self-limiting by construction.
      m_recoveryBase=MathMax(0.0,sunkCostCarried);
      double retryTerm=strat.includeRetryFeeInRecovery?strat.retryFee:0.0;
      m_requiredRecovery=(m_recoveryBase+retryTerm)*strat.recoveryCoverage*(1.0+strat.safetyBuffer);

      double mllPoints=stage.maxLossPct*100.0;   // MLL expressed in "percent units"
      double eff=(strat.hedgeEfficiency>0)?strat.hedgeEfficiency:1.0;

      // Cost-aware denominator. The hedge has to cover the sunk cost AND pay
      // its own way there, so the distance it earns over is the max-loss
      // distance LESS whatever friction will be taken out of it:
      //     K x MLL% - Lambda x K = sunk   =>   K = sunk / (MLL% - Lambda)
      // Lambda is measured, positive and bounded (CHedgeFriction clamps it to
      // half of MLL%), but the floor is re-asserted here so this class is
      // safe whatever gets passed in - an under-floored denominator is the
      // shape of the original runaway-K bug and must not be reachable.
      m_frictionAllowance=MathMax(0.0,MathMin(frictionPerUnitK,mllPoints*0.5));
      double denom=mllPoints-m_frictionAllowance;

      double ratio=(strat.hedgeRatio>0.0)?strat.hedgeRatio:0.0;
      m_hedgePerPercent=(denom>0)?ratio*m_requiredRecovery/denom/eff:0.0;     // Hedge/%
      m_recoveryPerLoss=m_hedgePerPercent*stage.riskPct*100.0;                // Hedge/Trade

      // Capital at risk for this stage = what the hedge gives up if the
      // account PASSES (the insurance premium actually paid). Measured against
      // the hedge account's capital.
      double passCost=m_hedgePerPercent*stage.targetPct*100.0;
      m_hedgeUtilization=(strat.startingHedgeCapital>0)?passCost/strat.startingHedgeCapital:0.0;
     }

   //--- row 11: what the hedge gives up if this stage is passed. This is the
   //    ONLY thing that carries into the next stage's sunk cost.
   double PassHedgeCost() const { return(m_hedgePerPercent*m_stageTargetPct*100.0); }

   //--- risk unit is a FIXED % of the stage's starting balance, not the
   //    fluctuating current balance. This matches how prop firms define
   //    max-loss (a fixed floor off the initial balance, not trailing) and
   //    is what makes MODEL!F ("losses to max loss" = maxLoss%/risk%) a
   //    clean integer count — the real v1 EA's OWN trade still compounds
   //    off live ACCOUNT_BALANCE (CRiskManager.LotForRisk); this is a
   //    separate bookkeeping layer that only borrows its R-multiple.
   //  maxLossPct CAPS the downside: a prop firm force-closes the account the
   //  instant equity touches the max-loss floor, so a losing trade can never
   //  take it further than that. Without the cap an account died at -13.31%
   //  on a 10% limit, and since the hedge is sized to return the sunk cost at
   //  EXACTLY -MLL, that over-shoot returned 133% of it - blowing up became
   //  profitable. With the cap, the account's total drawdown over a failed
   //  stage is always exactly MLL, so the hedge returns exactly the sunk cost
   //  no matter what path it took to get there.
   //  Returns the ACTUALLY applied P&L (post-cap) - the hedge mirrors this,
   //  not the raw R, or it would mirror a move that never happened.
   double ApplyTrade(const double R,const double riskPct,const double maxLossPct)
     {
      double pnl=m_startingBalance*riskPct*R;
      double floorBal=m_startingBalance*(1.0-maxLossPct);
      double ceilBal =m_startingBalance*(1.0+m_stageTargetPct);
      if(pnl<0 && m_balance+pnl<floorBal)
         pnl=floorBal-m_balance;   // clipped at the breach point
      // ...and clipped at the TARGET on the way up, for the same reason: the
      // stage is over the instant the boundary is touched. At RR 2.4 one
      // winning trade moves the account a full +8% - the entire Phase-1
      // target - so it lands ON target only by luck; measured overshoots ran
      // to +14.04%. That excess is discarded by the next StartStage() reset
      // anyway, yet the hedge had already paid premium on every point of it
      // (~-$1,608 across one month). Buying insurance on profit that is
      // thrown away is pure waste; in reality you close the moment the
      // target prints. Capped here, a passed stage costs exactly
      // Hedge/% x Target% - the sheet's row 11, path-independent.
      if(pnl>0 && m_balance+pnl>ceilBal)
         pnl=ceilBal-m_balance;
      m_balance+=pnl;
      if(m_balance>m_peakBalance) m_peakBalance=m_balance;
      if(m_balance<m_troughBalance) m_troughBalance=m_balance;
      m_tradeCount++;
      if(pnl>0) m_wins++; else if(pnl<0) m_losses++;
      return(pnl);
     }

   //--- call BEFORE ApplyTrade(), every trade, unconditionally — resets the
   //    daily-loss halt and the day's opening-balance snapshot the instant
   //    the calendar day rolls over, regardless of whether this account was
   //    halted yesterday. Must run even for a halted account, or it would
   //    never see a new day arrive (CanTakeTrade() would keep skipping it).
   void RollDayIfNeeded(const datetime t)
     {
      if(PhDayIndex(t)==m_lastTradeDay) return;
      m_lastTradeDay=PhDayIndex(t);
      m_dayStartBalance=m_balance;
      m_dailyHalt=false;
     }

   bool CanTakeTrade(const datetime t) const
     {
      return(!m_dailyHalt);
     }

   //--- call once per applied trade, right after ApplyTrade() (and after
   //    RollDayIfNeeded()); arms the halt once today's cumulative loss
   //    reaches the stage's DLL — Prop_hedge.xlsx's per-stage % daily-loss
   //    limit, not the old discrete "N full losses" counter. The loss is
   //    measured against the STAGE's fixed starting balance (same
   //    convention as MLL/CheckBlown), not a trailing daily balance.
   void RegisterDailyOutcome(const SPortfolioConfig &cfg)
     {
      double dailyLossFrac=(m_dayStartBalance-m_balance)/m_startingBalance;
      // DLL is exactly one full loss (= riskPct), so a clean stop-out lands
      // dead on the threshold - compare with a tolerance or float rounding
      // decides whether the day ends, at random.
      if(dailyLossFrac>=cfg.stages[m_phase].dailyLossPct-1e-9)
         m_dailyHalt=true;
     }

   //--- Small tolerance as a numerical-precision backstop only — with
   //    Prop_hedge.xlsx's riskPct = maxLossPct/tradesToFailTarget (exact
   //    division, e.g. 10/3), N full losses sum to maxLossPct to within
   //    float precision, so this should rarely matter in practice now.
   bool CheckBlown(const SPortfolioConfig &cfg) const
     {
      double drawdown=(m_startingBalance-m_balance)/m_startingBalance;
      // FLOAT-PRECISION epsilon only - NOT a half-risk-unit tolerance. That
      // older tolerance made sense when riskPct was the truncated 0.0333 (3
      // losses = 9.99%, just short of MLL), but riskPct is now exactly
      // MLL/tradesToFail, so N full losses land on MLL to the last bit.
      // Leaving the wide tolerance in place killed accounts at 8.33% instead
      // of 10% - and since the hedge is sized to return the sunk cost at a
      // FULL max-loss, an early death only returned 8.66/10 of it, quietly
      // breaking the "failing costs $0" invariant on every blow-up.
      return(drawdown>=cfg.stages[m_phase].maxLossPct-1e-9);
     }

   bool CheckPass(const SPortfolioConfig &cfg) const
     {
      double gain=(m_balance-m_startingBalance)/m_startingBalance;
      // ApplyTrade caps the balance exactly ON target, so this comparison sits
      // right on the boundary - same float-precision epsilon as CheckBlown.
      return(gain>=cfg.stages[m_phase].targetPct-1e-9);
     }

   //--- The sunk-cost ledger that sizes the hedge. DETERMINISTIC by design:
   //    it moves only on fees paid, a stage being passed (that stage's PASS
   //    cost, row 11), and payouts received. It is deliberately NOT fed the
   //    hedge's realised per-trade P&L — that feedback is what made K chase
   //    its own losses and blow up geometrically.
   void AddFee(const double fee)               { m_accruedSunkCost+=fee; m_feePaid+=fee; }
   //--- every hedge $ this account's own trades produced, for per-lineage
   //    attribution in the report (does NOT feed the K-sizing ledger)
   //--- execCost is carried alongside so the Accounts sheet can show WHY a
   //    lineage settled where it did: friction is charged per round turn, so
   //    a stage that grinds for 22 trades pays 22x what a 1-trade stage pays
   //    while recovering exactly the same amount.
   void   AddHedgePnl(const double d,const double execCost)
     { m_hedgePnl+=d; m_stageHedgePnl+=d; m_hedgeTrades++; m_hedgeExecCost+=execCost; }
   int    HedgeTrades()   const                { return(m_hedgeTrades); }
   double HedgeExecCost() const                { return(m_hedgeExecCost); }
   double HedgePnl()  const                    { return(m_hedgePnl); }
   double FeePaid()   const                    { return(m_feePaid); }
   //--- the lineage's bottom line: what it cost and what it returned
   double NetResult() const { return(m_hedgePnl+m_totalPayoutNet-m_feePaid); }
   //--- Book what passing this stage ACTUALLY cost the hedge, not what the
   //    workbook says it should have.
   //
   //    PassHedgeCost() is the theoretical premium K x target%. The hedge also
   //    paid spread/slippage/commission on every trade of the stage, and that
   //    was going nowhere: the ledger claims to hold "everything sunk into this
   //    lineage", so omitting it silently under-states the sunk cost, which
   //    under-sizes K on the NEXT stage, which is why a blown lineage settles
   //    short of $0 instead of at it. Measured on the 2026 5%-funded run this
   //    leak was $939 across 22 blown lineages - about half of the total
   //    shortfall (accounts 18/29 were ~$200/$100 of it on their own).
   //
   //    m_stageHedgePnl is this stage's realised hedge P&L; on a PASS it is
   //    negative and its magnitude IS premium + friction. Clamped at 3x the
   //    theoretical premium so a pathological grind can never blow the ledger
   //    up - same defensive reasoning as the K denominator floor.
   void AddPassHedgeCost()
     {
      double theoretical=PassHedgeCost();
      double actual=-m_stageHedgePnl;
      if(actual<theoretical) actual=theoretical;          // never book LESS than the model
      double cap=theoretical*3.0;
      if(cap>0.0 && actual>cap) actual=cap;
      m_accruedSunkCost+=actual;
     }
   void ReduceSunkCostByPayout(const double net){ m_accruedSunkCost-=net; }
   void RegisterRetry()                    { m_retries++; }
   void SeedRetries(const int n)           { m_retries=n; }
   bool IsDailyHalted()               const { return(m_dailyHalt); }
   void RegisterPayout(const double gross,const double net)
     { m_totalPayoutGross+=gross; m_totalPayoutNet+=net; }
   bool ReachedFundedOnce() const  { return(m_reachedFundedOnce); }
   void MarkReachedFunded()        { m_reachedFundedOnce=true; }

   //--- payout eligibility. The clock starts the moment the account BECOMES
   //    funded (PAYOUT_RULES: "days after funded activation"), NOT when it
   //    first hits the funded target - starting it at the target hit pushed
   //    every payout weeks later than it should be and, in a short backtest,
   //    past the end of the run entirely.
   void     ArmPayoutClock(const datetime activation,const int delayDays)
     { m_payoutEligibleAt=activation+(datetime)delayDays*86400; }
   datetime PayoutEligibleAt() const { return(m_payoutEligibleAt); }
   bool     HasLockedProfit()  const { return(m_hasLockedProfit); }
   void     MarkLockedProfit()       { m_hasLockedProfit=true; }
   bool     PayoutDone()       const { return(m_payoutDone); }
   void     MarkPayoutDone()         { m_payoutDone=true; }

   //--- withdrawable once the waiting period has elapsed AND there is banked
   //    profit to withdraw; whichever of the two happens last triggers it
   bool PayoutReady(const datetime now) const
     {
      return(m_status==PH_STATUS_ACTIVE && !m_payoutDone && m_hasLockedProfit
             && m_payoutEligibleAt>0 && now>=m_payoutEligibleAt);
     }

   void SetStatus(const ENUM_PH_STATUS s) { m_status=s; }

   //--- accessors
   int            Id()               const { return(m_id); }
   int            Retries()          const { return(m_retries); }
   ENUM_PH_PHASE  Phase()            const { return(m_phase); }
   ENUM_PH_STATUS Status()           const { return(m_status); }
   double         Balance()          const { return(m_balance); }
   double         StartingBalance()  const { return(m_startingBalance); }
   int            TradeCount()       const { return(m_tradeCount); }
   int            Wins()             const { return(m_wins); }
   int            Losses()           const { return(m_losses); }
   double         AccruedSunkCost()  const { return(m_accruedSunkCost); }
   double         RecoveryBase()     const { return(m_recoveryBase); }
   double         RequiredRecovery() const { return(m_requiredRecovery); }
   double         RecoveryPerLoss()  const { return(m_recoveryPerLoss); }
   double         HedgePerPercent()  const { return(m_hedgePerPercent); }
   double         FrictionAllowance() const { return(m_frictionAllowance); }
   double         HedgeUtilization() const { return(m_hedgeUtilization); }
   double         TotalPayoutGross() const { return(m_totalPayoutGross); }
   double         TotalPayoutNet()   const { return(m_totalPayoutNet); }
   datetime       SpawnTime()        const { return(m_spawnTime); }
   datetime       StageStartTime()   const { return(m_stageStartTime); }
  };

#endif // PROP_HEDGE_FIRM_ACCOUNT_MQH
