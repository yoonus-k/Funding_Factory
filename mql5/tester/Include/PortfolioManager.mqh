//+------------------------------------------------------------------+
//|                                              PortfolioManager.mqh |
//|  Owns a SEQUENCE of CFirmAccount attempts (never more than one    |
//|  ACTIVE at a time) + the one CHedgeAccount. Spawn() refuses a new |
//|  attempt while one is already active; the instant that attempt   |
//|  fails — at any phase, including Funded — the caller spawns the  |
//|  next one. OnTradeClosed() fans the real closed trade's           |
//|  R-multiple out to whichever single account is currently active, |
//|  advances phases / retries failures / schedules funded payouts,  |
//|  and logs every lifecycle event to the report.                   |
//+------------------------------------------------------------------+
#ifndef PROP_HEDGE_PORTFOLIO_MANAGER_MQH
#define PROP_HEDGE_PORTFOLIO_MANAGER_MQH

#include "PortfolioConfig.mqh"
#include "FirmAccount.mqh"
#include "HedgeAccount.mqh"
#include "HedgeFriction.mqh"
#include "PortfolioReport.mqh"

class CPortfolioManager
  {
private:
   SPortfolioConfig  m_cfg;
   CFirmAccount      m_accounts[];
   CHedgeAccount     m_hedge;
   CHedgeFriction    m_friction;
   CPortfolioReport  m_report;

   //--- ONE pooled bankroll. The hedge account and the fee/payout ledger are
   //    not separate piles of money: payout cash funds the next challenge fee
   //    and tops the hedge account back up. Simulating them as isolated pools
   //    let the hedge balance run to -4,806 on 3,000 of stated capital while
   //    26,400 of payouts sat in another column - so the run kept trading an
   //    account that was margin-called in May, and 6 of 11 graduations were
   //    unreachable in practice. Pooled, the same run never drops below 894.
   double m_bankroll;
   double m_bankrollStart;
   double m_bankrollMin;
   datetime m_bankrollMinAt;
   double m_bankrollPeak;
   double m_bankrollMaxDD;
   bool   m_insolvent;

   //--- the same bankroll with the hedge switched off entirely: fees out,
   //    payouts in, nothing else. Run side by side at zero cost so the
   //    report can state what the insurance actually bought, instead of
   //    leaving "is hedging worth it?" as an article of faith.
   double m_unhedged;
   double m_unhedgedMin;
   double m_unhedgedPeak;
   double m_unhedgedMaxDD;

   void MoveCashUnhedged(const double delta)
     {
      m_unhedged+=delta;
      if(m_unhedged>m_unhedgedPeak) m_unhedgedPeak=m_unhedged;
      double dd=m_unhedgedPeak-m_unhedged;
      if(dd>m_unhedgedMaxDD) m_unhedgedMaxDD=dd;
      if(m_unhedged<m_unhedgedMin) m_unhedgedMin=m_unhedged;
     }

   int    m_nextAccountId;
   int    m_totalSpawned;
   int    m_totalFailed;
   int    m_totalReachedFunded;
   int    m_totalGraduated;   // banked a first payout and left the sim
   double m_totalFeesPaid;
   double m_totalPayoutGross;
   double m_totalPayoutNet;

   //--- every cash movement in the venture goes through here, so the minimum
   //    it ever reaches IS the capital the whole scheme actually requires
   void MoveCash(const double delta,const datetime when,const string what)
     {
      m_bankroll+=delta;
      if(m_bankroll>m_bankrollPeak) m_bankrollPeak=m_bankroll;
      double dd=m_bankrollPeak-m_bankroll;
      if(dd>m_bankrollMaxDD) m_bankrollMaxDD=dd;
      if(m_bankroll<m_bankrollMin){ m_bankrollMin=m_bankroll; m_bankrollMinAt=when; }
      if(m_bankroll<0 && !m_insolvent)
        {
         m_insolvent=true;
         m_report.LogEvent(when,0,PH_PHASE_NONE,PH_REASON_INSOLVENT,0.0,0.0,m_bankroll,
                            "bankroll went negative on "+what+" - everything after this is unfundable");
        }
     }

   //--- 0 or 1 by construction — Spawn() never lets a second attempt start
   //    while one is still active. Kept as a count (not a bool) because it
   //    doubles as the report's "still active at end of run" figure.
   int ActiveCount() const
     {
      int n=0;
      for(int i=0;i<ArraySize(m_accounts);i++)
         if(m_accounts[i].Status()==PH_STATUS_ACTIVE) n++;
      return(n);
     }

   //--- Withdraw + graduate, if this account is eligible right now. Two
   //    conditions, whichever lands LAST triggers it:
   //      1. the waiting period since funded activation has elapsed
   //      2. the account has locked in at least one funded target (there is
   //         actually profit to withdraw)
   //    On payout the account has covered its own costs and is risk-free
   //    capital, so it leaves the simulation and a fresh challenge starts -
   //    that is the cycle. Returns true if a payout happened.
   bool TryPayout(const int idx,const datetime now)
     {
      if(!m_accounts[idx].PayoutReady(now)) return(false);

      ENUM_PH_PHASE ph=m_accounts[idx].Phase();
      double gross=m_cfg.firm.accountSize*m_cfg.stages[ph].targetPct;
      double net=gross*m_cfg.stages[ph].splitPct*(1.0-m_cfg.strategy.taxWithdrawalFriction);

      m_totalPayoutGross+=gross;
      m_totalPayoutNet+=net;
      MoveCash(net,now,"payout received");
      MoveCashUnhedged(net);
      m_accounts[idx].RegisterPayout(gross,net);
      m_accounts[idx].MarkPayoutDone();
      // sunk cost was already retired at accrual, on the profit-lock that
      // earned this - retiring it again here would double-count.
      m_report.LogEvent(now,m_accounts[idx].Id(),ph,PH_REASON_PAID,
                         m_accounts[idx].Balance(),0.0,m_hedge.Balance(),
                         "gross "+DoubleToString(gross,2)+" net "+DoubleToString(net,2));

      m_accounts[idx].SetStatus(PH_STATUS_COMPLETED);
      m_totalGraduated++;
      m_report.LogEvent(now,m_accounts[idx].Id(),ph,PH_REASON_GRADUATED,
                         m_accounts[idx].Balance(),0.0,m_hedge.Balance(),
                         "retired to external trading; banked "+DoubleToString(net,2));
      Spawn(now,false,0);   // fresh lineage, fresh fee - nothing failed here
      return(true);
     }

public:
   void Init(const SPortfolioConfig &cfg,const bool writeReport,const string reportPath)
     {
      m_cfg=cfg;
      ArrayResize(m_accounts,0);
      m_hedge.Init(cfg.strategy.startingHedgeCapital);
      m_report.Init(writeReport,reportPath);
      m_nextAccountId=1;
      m_totalSpawned=0; m_totalFailed=0; m_totalReachedFunded=0; m_totalGraduated=0;
      m_totalFeesPaid=0; m_totalPayoutGross=0; m_totalPayoutNet=0;
      m_bankroll=cfg.strategy.startingHedgeCapital;
      m_bankrollStart=m_bankroll; m_bankrollMin=m_bankroll;
      m_bankrollPeak=m_bankroll; m_bankrollMaxDD=0; m_bankrollMinAt=0;
      m_insolvent=false;
      m_unhedged=m_bankroll; m_unhedgedMin=m_bankroll;
      m_unhedgedPeak=m_bankroll; m_unhedgedMaxDD=0;
      m_friction.Reset();
      m_friction.Seed(cfg);
     }

   //--- returns the new account's index, or -1 if an attempt is already
   //    active (sequential: never more than one at a time)
   int Spawn(const datetime t,const bool isRetry,const int seedRetries=0)
     {
      if(ActiveCount()>=1) return(-1);

      int idx=ArraySize(m_accounts);
      ArrayResize(m_accounts,idx+1);
      m_accounts[idx].Init(m_nextAccountId,t);
      m_accounts[idx].SeedRetries(seedRetries);
      double fee=isRetry?m_cfg.strategy.retryFee:m_cfg.firm.challengeFee;
      m_accounts[idx].AddFee(fee);
      m_totalFeesPaid+=fee;
      MoveCash(-fee,t,"challenge fee");
      MoveCashUnhedged(-fee);
      m_friction.CloseStage(false);   // safety reset; a no-op if the outcome site already closed it
      m_accounts[idx].StartStage(PH_PHASE_1,m_cfg,m_accounts[idx].AccruedSunkCost(),t,
                                 m_friction.FrictionPerUnitK(PH_PHASE_1,m_cfg));
      m_hedge.UpdateUtilization(m_accounts[idx].HedgeUtilization());

      m_report.LogEvent(t,m_accounts[idx].Id(),PH_PHASE_1,
                         isRetry?PH_REASON_RETRY_PURCHASED:PH_REASON_SPAWNED,
                         m_accounts[idx].Balance(),0.0,m_hedge.Balance(),
                         "fee "+DoubleToString(fee,2)
                         +" | hedge $/1% "+DoubleToString(m_accounts[idx].HedgePerPercent(),2));

      m_totalSpawned++;
      m_nextAccountId++;
      return(idx);
     }

   //--- feed one real closed trade's R-multiple + hedge adjustment to every
   //    account still on duty; drives phase advance / blow / retry / payout
   void OnTradeClosed(const double profitMoney,const double riskMoney,
                      const double realLots,const datetime closeTime)
     {
      double R=(riskMoney!=0.0)?profitMoney/riskMoney:0.0;
      int n=ArraySize(m_accounts);
      for(int i=0;i<n;i++)
        {
         if(m_accounts[i].Status()!=PH_STATUS_ACTIVE) continue;
         m_accounts[i].RollDayIfNeeded(closeTime); // must run even if halted, or a new day never arrives
         if(!m_accounts[i].CanTakeTrade(closeTime)) continue;

         ENUM_PH_PHASE ph=m_accounts[i].Phase();
         double riskPct=m_cfg.stages[ph].riskPct;

         double acctPnl=m_accounts[i].ApplyTrade(R,riskPct,m_cfg.stages[ph].maxLossPct);
         m_accounts[i].RegisterDailyOutcome(m_cfg);

         // The hedge mirrors the account's ACTUALLY REALISED % move (post
         // max-loss cap), so a blown stage's total hedge gain is always
         // exactly K x MLL% = the sunk cost, whatever path it took.
         // The hedge BALANCE takes this real per-trade P&L; what it must NOT
         // do is feed back into the sunk-cost ledger that sizes K — see
         // FirmAccount::StartStage.
         double acctMovePct=(m_accounts[i].StartingBalance()>0)
                            ?acctPnl/m_accounts[i].StartingBalance()*100.0:0.0;

         // Hedge lot size, derived per trade. The hedge must return
         // Hedge/Trade ($200 in P1, $324 in Funded) for the SAME price move
         // that costs the challenge account one full stop. The real trade
         // risked riskMoney over that move on realLots, so:
         //     hedgeLots = realLots x Hedge/Trade / riskMoney
         // This is scale-invariant to the MT5 account size - halve the real
         // balance and realLots and riskMoney both halve, leaving hedgeLots
         // unchanged - which is exactly the independence the sim requires.
         double hedgeLots=(riskMoney>0.0)
                          ?realLots*m_accounts[i].RecoveryPerLoss()/riskMoney:0.0;
         double execCost=hedgeLots*m_cfg.exec.costPerLotRoundTurn
                        +m_cfg.exec.fixedCostPerTrade;

         // Feed the friction estimator, NOT the sunk-cost ledger. What goes in
         // here is a cost RATE (execCost / Hedge-per-Trade), which is positive,
         // bounded by the broker tariff over the stop distance, and only ever
         // reaches K through a clamped denominator on the NEXT stage. Realised
         // hedge P&L still never touches K - that was the -$76,717 bug.
         m_friction.ObserveTrade(ph,m_accounts[i].HedgePerPercent(),
                                 riskPct*100.0,execCost);

         double hedgeDelta=m_hedge.ApplyTradeEvent(m_accounts[i].HedgePerPercent(),acctMovePct,
                                                    execCost,hedgeLots);
         m_accounts[i].AddHedgePnl(hedgeDelta,execCost); // per-lineage attribution for the report
         MoveCash(hedgeDelta,closeTime,"hedge trade");

         // one row per applied trade, so the hedge can be tracked trade by trade
         if(m_cfg.sim.logEveryTrade)
            m_report.LogEvent(closeTime,m_accounts[i].Id(),ph,PH_REASON_TRADE,
                               m_accounts[i].Balance(),hedgeDelta,m_hedge.Balance(),
                               StringFormat("R %.2f | acct %+.2f | hedge $/1%% %.2f",
                                            R,acctPnl,m_accounts[i].HedgePerPercent()));

         if(m_accounts[i].IsDailyHalted())
            m_report.LogEvent(closeTime,m_accounts[i].Id(),ph,PH_REASON_DAILY_LOSS,
                               m_accounts[i].Balance(),0.0,m_hedge.Balance(),
                               "one full loss - done for the day");

         if(m_accounts[i].CheckBlown(m_cfg))
           {
            m_report.LogEvent(closeTime,m_accounts[i].Id(),ph,PH_REASON_BLOWN,
                               m_accounts[i].Balance(),0.0,m_hedge.Balance(),
                               "drawdown reached stage max-loss");
            m_accounts[i].SetStatus(PH_STATUS_FAILED);
            m_totalFailed++;
            m_friction.CloseStage(true);   // this is the path K is sized for - record it
            if(m_cfg.sim.autoRetryAfterFail &&
               (m_cfg.sim.maxRetries==0 || m_accounts[i].Retries()<m_cfg.sim.maxRetries))
               Spawn(closeTime,true,m_accounts[i].Retries()+1);
           }
         else if(m_accounts[i].CheckPass(m_cfg))
           {
            m_report.LogEvent(closeTime,m_accounts[i].Id(),ph,PH_REASON_PHASE_PASSED,
                               m_accounts[i].Balance(),0.0,m_hedge.Balance(),"target reached");
            int next=NextActiveStage(m_cfg,(int)ph);
            if(next==(int)PH_PHASE_NONE)
              {
               if(m_cfg.stages[ph].payoutEligible)
                 {
                  // Funded profit-lock. The hedge paid this run's PASS premium
                  // (row 11); the earnings it bought are credited ONCE, on the
                  // first lock, which retires the sunk ledger and drops K to 0.
                  // Booking the premium without those earnings is what made
                  // sunk cost - and therefore K - compound 1.3x per lock.
                  m_accounts[i].AddPassHedgeCost();
                  if(!m_accounts[i].HasLockedProfit())
                    {
                     m_accounts[i].MarkLockedProfit();
                     double gross=m_cfg.firm.accountSize*m_cfg.stages[ph].targetPct;
                     double net=gross*m_cfg.stages[ph].splitPct*(1.0-m_cfg.strategy.taxWithdrawalFriction);
                     m_accounts[i].ReduceSunkCostByPayout(net);
                    }
                  m_friction.CloseStage(false);
                  m_accounts[i].StartStage(ph,m_cfg,m_accounts[i].AccruedSunkCost(),closeTime,
                                           m_friction.FrictionPerUnitK(ph,m_cfg));
                  m_hedge.UpdateUtilization(m_accounts[i].HedgeUtilization());
                  // withdraw the moment BOTH the waiting period has elapsed and
                  // profit is banked; if the wait is still running this is a
                  // no-op and OnHeartbeat picks it up on the eligibility date.
                  TryPayout(i,closeTime);
                 }
               else
                  m_accounts[i].SetStatus(PH_STATUS_COMPLETED);
              }
            else
              {
               // Passing P1/P2 costs the hedge this stage's PASS premium
               // (row 11); that is exactly what the sheet carries into the
               // next stage's Hedge/% denominator.
               m_accounts[i].AddPassHedgeCost();
               m_friction.CloseStage(false);
               m_accounts[i].StartStage((ENUM_PH_PHASE)next,m_cfg,m_accounts[i].AccruedSunkCost(),closeTime,
                                        m_friction.FrictionPerUnitK((ENUM_PH_PHASE)next,m_cfg));
               m_hedge.UpdateUtilization(m_accounts[i].HedgeUtilization());

               // Entering Funded IS the activation event: it starts the payout
               // waiting period (PAYOUT_RULES: "days after funded activation").
               // Starting that clock at the first funded TARGET hit instead -
               // which is what this used to do - pushed every payout days or
               // weeks later than it should be, and in a short backtest past
               // the end of the run entirely, so none ever fired.
               if(m_cfg.stages[next].payoutEligible && !m_accounts[i].ReachedFundedOnce())
                 {
                  m_accounts[i].MarkReachedFunded();
                  m_totalReachedFunded++;
                  m_accounts[i].ArmPayoutClock(closeTime,m_cfg.payout.firstPayoutDelayDays);
                  m_report.LogEvent(closeTime,m_accounts[i].Id(),(ENUM_PH_PHASE)next,
                                     PH_REASON_FUNDED_ACTIVATED,m_accounts[i].Balance(),
                                     0.0,m_hedge.Balance(),
                                     "payout unlocks "+TimeToString(m_accounts[i].PayoutEligibleAt(),TIME_DATE));
                 }
              }
           }
        }
     }

   //--- call every bar even without a trade close: the payout unlock is a
   //    CALENDAR date, so it must be able to fire on a quiet day rather than
   //    waiting for the next trade to happen to close.
   void OnHeartbeat(const datetime now)
     {
      for(int i=0;i<ArraySize(m_accounts);i++)
         if(m_accounts[i].PayoutReady(now)) { TryPayout(i,now); break; }
     }

   void Finalize()
     {
      int stillActive=0;
      SPhEffectiveness eff;
      eff.nBlown=0; eff.nGraduated=0;
      eff.meanBlownHedged=0; eff.meanGradHedged=0;
      double sumBlown=0,sumGrad=0,sumGradPayout=0,sumBlownFee=0,sumGradFee=0;

      for(int i=0;i<ArraySize(m_accounts);i++)
        {
         if(m_accounts[i].Status()==PH_STATUS_ACTIVE) stillActive++;
         string outcome=(m_accounts[i].Status()==PH_STATUS_FAILED)?"BLOWN"
                        :(m_accounts[i].Status()==PH_STATUS_COMPLETED)?"GRADUATED":"ACTIVE";
         m_report.AddAccountRow(m_accounts[i].Id(),PhPhaseName(m_accounts[i].Phase()),outcome,
                                 m_accounts[i].FeePaid(),m_accounts[i].HedgePnl(),
                                 m_accounts[i].TotalPayoutNet(),m_accounts[i].NetResult(),
                                 m_accounts[i].HedgeTrades(),m_accounts[i].HedgeExecCost());

         // Per-outcome settlement, hedged and unhedged, so the report can state
         // the break-even pass rate instead of assuming one. Only SETTLED
         // lineages count - an account still mid-challenge has no outcome yet.
         if(m_accounts[i].Status()==PH_STATUS_FAILED)
           {
            eff.nBlown++; sumBlown+=m_accounts[i].NetResult();
            sumBlownFee+=m_accounts[i].FeePaid();
           }
         else if(m_accounts[i].Status()==PH_STATUS_COMPLETED)
           {
            eff.nGraduated++; sumGrad+=m_accounts[i].NetResult();
            sumGradFee+=m_accounts[i].FeePaid();
            sumGradPayout+=m_accounts[i].TotalPayoutNet();
           }
        }
      eff.meanBlownHedged  =(eff.nBlown>0)?sumBlown/eff.nBlown:0.0;
      eff.meanGradHedged   =(eff.nGraduated>0)?sumGrad/eff.nGraduated:0.0;
      eff.meanBlownUnhedged=(eff.nBlown>0)?-sumBlownFee/eff.nBlown:0.0;
      eff.meanGradUnhedged =(eff.nGraduated>0)?(sumGradPayout-sumGradFee)/eff.nGraduated:0.0;
      eff.hedgedNet   =m_hedge.NetPnl()+m_totalPayoutNet-m_totalFeesPaid;
      eff.unhedgedNet =m_unhedged-m_bankrollStart;
      eff.unhedgedMin =m_unhedgedMin;
      eff.unhedgedMaxDD=m_unhedgedMaxDD;
      eff.lambdaMean   =m_friction.LambdaMean();
      eff.lambdaSamples=m_friction.Samples();

      m_report.WriteSummaryAndFlush(m_cfg,m_hedge,m_totalSpawned,m_totalFailed,
                                     m_totalReachedFunded,m_totalGraduated,stillActive,
                                     m_totalFeesPaid,m_totalPayoutGross,m_totalPayoutNet,
                                     m_bankrollStart,m_bankroll,m_bankrollMin,
                                     m_bankrollMaxDD,m_insolvent,eff);
      PrintFormat("[PH] CAPITAL: start %.2f  low %.2f%s  end %.2f  maxDD %.2f",
                  m_bankrollStart,m_bankrollMin,
                  m_insolvent?" (WENT NEGATIVE - unfundable)":"",m_bankroll,m_bankrollMaxDD);
     }

   //--- the currently active account's stage numbers, for the EA to push
   //    into the live v1 engine's risk/target settings. false if no account
   //    is active (e.g. retry budget exhausted) — caller should leave the
   //    live settings as last-known and surface that state once.
   bool CurrentActivePhaseParams(ENUM_PH_PHASE &phase,double &riskPct,
                                 double &targetPct,double &dailyLossPct) const
     {
      for(int i=0;i<ArraySize(m_accounts);i++)
        {
         if(m_accounts[i].Status()!=PH_STATUS_ACTIVE) continue;
         phase=m_accounts[i].Phase();
         riskPct=m_cfg.stages[phase].riskPct;
         targetPct=m_cfg.stages[phase].targetPct;
         dailyLossPct=m_cfg.stages[phase].dailyLossPct;
         return(true);
        }
      return(false);
     }

   //--- live KPI accessors (for a dashboard panel)
   int    TotalSpawned()       const { return(m_totalSpawned); }
   int    TotalFailed()        const { return(m_totalFailed); }
   int    TotalReachedFunded() const { return(m_totalReachedFunded); }
   int    TotalGraduated()     const { return(m_totalGraduated); }
   int    ActiveCountPublic()  const { return(ActiveCount()); }
   double TotalFeesPaid()      const { return(m_totalFeesPaid); }
   double TotalPayoutGross()   const { return(m_totalPayoutGross); }
   double TotalPayoutNet()     const { return(m_totalPayoutNet); }
   double HedgeBalance()       const { return(m_hedge.Balance()); }
   double HedgeNetPnl()        const { return(m_hedge.NetPnl()); }
   double HedgePeakUtilization() const { return(m_hedge.PeakUtilization()); }
   double Bankroll()           const { return(m_bankroll); }
   double BankrollMin()        const { return(m_bankrollMin); }
   bool   IsInsolvent()        const { return(m_insolvent); }
   double NetPortfolioPnl()    const { return(m_hedge.NetPnl()+m_totalPayoutNet-m_totalFeesPaid); }
  };

#endif // PROP_HEDGE_PORTFOLIO_MANAGER_MQH
