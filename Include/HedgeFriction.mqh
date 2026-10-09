//+------------------------------------------------------------------+
//| HedgeFriction.mqh                                                |
//|  Self-calibrating estimate of how much of a stage's hedge payout |
//|  its OWN execution costs will eat, so FirmAccount::StartStage()  |
//|  can size K to recover the sunk cost NET of that friction        |
//|  instead of gross of it.                                        |
//|                                                                  |
//|  THE UNIT: lambda                                                |
//|  ---------------------                                           |
//|  For one hedge round turn:                                       |
//|        hedgeLots = realLots x (K x risk%) / riskMoney            |
//|                  = (K x risk%) / (SLpoints x pointValue)         |
//|    (realLots cancels - riskMoney IS realLots x SL x pointValue)  |
//|        execCost  = hedgeLots x costPerLot + fixed                |
//|  so                                                              |
//|        lambda := execCost / (K x risk%)                          |
//|                = costPerLot / (SLpoints x pointValue) + small    |
//|                                                                  |
//|  lambda is therefore a property of the STOP DISTANCE and the     |
//|  broker's cost per lot ONLY - it does not depend on K, on the    |
//|  phase, or on the account size. That is what makes a single      |
//|  running estimate legitimate. Measured on the 2026 run: mean     |
//|  0.0566, median 0.0513 (i.e. ~5.7% of every hedge payout is      |
//|  friction), implied median stop $6.24 at $32/lot round turn.     |
//|                                                                  |
//|  THE SIZING CONSEQUENCE                                          |
//|  ----------------------                                          |
//|  Over a stage of T hedge round turns the friction bill is        |
//|        T x lambda x risk% x K   ==   Lambda x K                  |
//|  and the requirement "a FAIL returns the sunk cost NET" becomes  |
//|        K x MLL% - Lambda x K = sunk                              |
//|    =>  K = sunk / (MLL% - Lambda)                                |
//|  which is the only change this file exists to supply. With zero  |
//|  execution costs Lambda is 0 and K collapses to the workbook's   |
//|  own sunk/MLL% exactly, so the validator's invariants are        |
//|  untouched.                                                      |
//|                                                                  |
//|  WHY THIS IS NOT THE bug-1 FEEDBACK LOOP                         |
//|  ---------------------------------------                         |
//|  The first build fed the hedge's REALISED P&L back into the      |
//|  sunk-cost ledger that sizes K. That is unbounded and signed: a  |
//|  hedge loss raised K, which raised the next loss, compounding    |
//|  ~1.31x per cycle (-$76,717). What is fed back here is a COST    |
//|  RATE - strictly positive, strictly bounded by the broker's      |
//|  tariff divided by the stop distance, and it enters only through |
//|  a denominator that is hard-clamped below (see kMaxFrictionShare)|
//|  so K can at most double. Realised hedge P&L still never touches |
//|  K.                                                              |
//+------------------------------------------------------------------+
#ifndef PROP_HEDGE_HEDGE_FRICTION_MQH
#define PROP_HEDGE_HEDGE_FRICTION_MQH

#include "PortfolioConfig.mqh"

class CHedgeFriction
  {
private:
   //--- friction may never be credited with eating more than this share of the
   //    max-loss distance. At 0.5 the gross-up factor tops out at 2x. Beyond
   //    that the denominator would collapse towards zero and K would explode -
   //    the exact failure mode of the original feedback bug, so it is fenced
   //    off numerically rather than trusted not to happen.
   static double     MaxFrictionShare() { return(0.50); }
   static double     Alpha()            { return(0.20); }  // EMA weight on a new sample

   double            m_lambda;        // running estimate, unit-free
   int               m_lambdaSamples;
   double            m_lambdaSum;     // simple mean, for the report

   double            m_tradesPerStage[3];
   int               m_stageSamples[3];

   int               m_openTrades;    // trades seen in the stage currently running
   ENUM_PH_PHASE     m_openPhase;

public:
                     CHedgeFriction() { Reset(); }

   void Reset()
     {
      m_lambda=0.0; m_lambdaSamples=0; m_lambdaSum=0.0;
      for(int i=0;i<3;i++){ m_tradesPerStage[i]=0.0; m_stageSamples[i]=0; }
      m_openTrades=0; m_openPhase=PH_PHASE_NONE;
     }

   //--- seed trades-per-stage from the workbook's own N (losses to max loss).
   //    It is the theoretical minimum path to a failure and a sane prior for
   //    the very first stage, before anything has been measured.
   void Seed(const SPortfolioConfig &cfg)
     {
      for(int i=0;i<3;i++)
        {
         m_tradesPerStage[i]=(double)MathMax(1,cfg.stages[i].tradesToFailTarget);
         m_stageSamples[i]=0;
        }
     }

   //--- one hedge round turn just settled. K and riskPctPoints describe the
   //    hedge that was actually placed; execCost is what it actually cost.
   void ObserveTrade(const ENUM_PH_PHASE phase,const double hedgePerPercent,
                     const double riskPctPoints,const double execCost)
     {
      m_openPhase=phase;
      m_openTrades++;
      double denom=hedgePerPercent*riskPctPoints;   // = Hedge/Trade, in dollars
      if(denom<=0.0 || execCost<=0.0) return;       // hedge switched off, or frictionless run
      double lam=execCost/denom;
      if(lam<=0.0 || lam>=1.0) return;              // nonsense sample, ignore
      m_lambdaSamples++;
      m_lambdaSum+=lam;
      m_lambda=(m_lambdaSamples==1)?lam:(1.0-Alpha())*m_lambda+Alpha()*lam;
     }

   //--- A stage ended: start the next one clean, and if it ended in a BLOW-UP
   //    fold its trade count into the per-phase estimate.
   //
   //    Only failed stages count, deliberately. K is sized to make the FAILURE
   //    path whole, so the friction that matters is the friction incurred on
   //    the way to a failure - and failing stages are materially longer than
   //    passing ones (measured on the 2026 run: P1 5.0 trades vs 3.7, P2 7.8
   //    vs 3.5). Blending the two under-sizes the cover on exactly the path it
   //    exists to cover: conditioning on failures cut the residual leak from
   //    -$58 to -$45 per blown lineage. Idempotent - a second call with no
   //    trades since the last one records nothing.
   void CloseStage(const bool failed)
     {
      int i=(int)m_openPhase;
      if(failed && i>=0 && i<3 && m_openTrades>0)
        {
         m_stageSamples[i]++;
         m_tradesPerStage[i]=(m_stageSamples[i]==1)
                             ?(double)m_openTrades
                             :(1.0-Alpha())*m_tradesPerStage[i]+Alpha()*(double)m_openTrades;
        }
      m_openTrades=0; m_openPhase=PH_PHASE_NONE;
     }

   //--- Lambda for the stage about to start, expressed in the same "percent
   //    points" units as MLL so StartStage() can subtract it directly.
   //    Returns 0 when cost-aware sizing is off or nothing has been measured,
   //    which reproduces the workbook exactly.
   double FrictionPerUnitK(const ENUM_PH_PHASE phase,const SPortfolioConfig &cfg) const
     {
      if(!cfg.strategy.costAwareHedgeSizing) return(0.0);
      if(m_lambdaSamples<=0)                 return(0.0);
      int i=(int)phase;
      if(i<0 || i>=3)                        return(0.0);

      double t=m_tradesPerStage[i];
      if(t<1.0) t=1.0;
      double lambda=t*m_lambda*cfg.stages[i].riskPct*100.0;

      double cap=cfg.stages[i].maxLossPct*100.0*MaxFrictionShare();
      return(MathMin(lambda,cap));
     }

   //--- report accessors
   double LambdaEma()  const { return(m_lambda); }
   double LambdaMean() const { return((m_lambdaSamples>0)?m_lambdaSum/m_lambdaSamples:0.0); }
   int    Samples()    const { return(m_lambdaSamples); }
   double TradesPerStage(const ENUM_PH_PHASE p) const
     { int i=(int)p; return((i>=0 && i<3)?m_tradesPerStage[i]:0.0); }
  };

#endif // PROP_HEDGE_HEDGE_FRICTION_MQH
