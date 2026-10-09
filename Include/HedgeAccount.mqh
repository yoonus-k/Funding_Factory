//+------------------------------------------------------------------+
//|                                                 HedgeAccount.mqh |
//|  The one shared external "personal" hedge account. Generalizes   |
//|  MODEL!M (net recovery at max loss) and MODEL!O (hedge loss if   |
//|  target hit) into a single continuous per-trade rule:            |
//|                                                                  |
//|    hedge P&L  = -K x (R x riskPct x 100)                         |
//|                                                                  |
//|  applied every time ANY active account's real trade closes — the |
//|  account loses (R<0) -> hedge is credited; the account wins      |
//|  (R>0) -> hedge is debited (it was insurance that wasn't needed).|
//|  Collapses to MODEL!M when an account takes exactly F full       |
//|  losses in a row, and to MODEL!O when it runs straight to        |
//|  target — see Tools/Validate_PortfolioMath.mq5.                  |
//+------------------------------------------------------------------+
#ifndef PROP_HEDGE_HEDGE_ACCOUNT_MQH
#define PROP_HEDGE_HEDGE_ACCOUNT_MQH

#include "PortfolioConfig.mqh"

class CHedgeAccount
  {
private:
   double m_startingCapital;
   double m_balance;
   double m_totalRecoveryCredited; // sum of positive hedge P&L events
   double m_totalInsuranceCost;    // sum of negative hedge P&L events (abs)
   double m_totalExecCost;
   double m_totalLots;             // hedge lots traded across the run
   int    m_tradeCount;            // hedge round turns
   double m_peakUtilization;       // max V (=J/startingHedgeCapital) seen at any StartStage()

public:
   void Init(const double startingCapital)
     {
      m_startingCapital=startingCapital;
      m_balance=startingCapital;
      m_totalRecoveryCredited=0;
      m_totalInsuranceCost=0;
      m_totalExecCost=0;
      m_totalLots=0; m_tradeCount=0;
      m_peakUtilization=0;
     }

   //--- one real trade's hedge adjustment. Takes the challenge account's
   //    ACTUALLY REALISED move in percent units (e.g. -3.3333 for a full
   //    loss), NOT the raw R: when a loss is clipped at the max-loss floor
   //    the hedge must mirror the clipped move, otherwise it books a gain on
   //    a price move the dead account never actually took.
   double ApplyTradeEvent(const double hedgePerPercent,const double acctMovePct,
                           const double execCost,const double hedgeLots=0.0)
     {
      m_totalLots+=hedgeLots;
      m_tradeCount++;
      double pnl=-hedgePerPercent*acctMovePct;
      double net=pnl-execCost;
      m_balance+=net;
      if(pnl>0) m_totalRecoveryCredited+=pnl;
      else      m_totalInsuranceCost+=(-pnl);
      m_totalExecCost+=execCost;
      return(net);
     }

   void UpdateUtilization(const double v) { if(v>m_peakUtilization) m_peakUtilization=v; }

   bool IsOverUtilized(const SPortfolioConfig &cfg) const
     { return(m_peakUtilization>cfg.strategy.maxHedgeCapitalUtilization); }

   double StartingCapital()      const { return(m_startingCapital); }
   double Balance()               const { return(m_balance); }
   double NetPnl()                 const { return(m_balance-m_startingCapital); }
   double TotalRecoveryCredited() const { return(m_totalRecoveryCredited); }
   double TotalInsuranceCost()    const { return(m_totalInsuranceCost); }
   double TotalExecCost()         const { return(m_totalExecCost); }
   double TotalLots()             const { return(m_totalLots); }
   int    HedgeTradeCount()       const { return(m_tradeCount); }
   double AvgLotsPerTrade()       const { return(m_tradeCount>0?m_totalLots/m_tradeCount:0.0); }
   double PeakUtilization()       const { return(m_peakUtilization); }
  };

#endif // PROP_HEDGE_HEDGE_ACCOUNT_MQH
