//+------------------------------------------------------------------+
//|                                                PortfolioReport.mqh |
//|  Per-account lifecycle event log + end-of-run styled-Excel export. |
//|  Same XML-writing pattern as Sessions_Strategy/v1's TradeJournal.  |
//|  mqh (colored rows, a header, a summary block) so the report      |
//|  opens the same way in Excel.                                     |
//+------------------------------------------------------------------+
#ifndef PROP_HEDGE_PORTFOLIO_REPORT_MQH
#define PROP_HEDGE_PORTFOLIO_REPORT_MQH

#include "PortfolioConfig.mqh"
#include "HedgeAccount.mqh"

string PhPhaseName(const ENUM_PH_PHASE p)
  {
   switch(p)
     {
      case PH_PHASE_1:      return("Phase 1");
      case PH_PHASE_2:      return("Phase 2");
      case PH_PHASE_FUNDED: return("Funded");
      case PH_PHASE_4:      return("Stage 4");
      case PH_PHASE_5:      return("Stage 5");
      case PH_PHASE_6:      return("Stage 6");
      default:              return("-");
     }
  }

string PhReasonName(const ENUM_PH_REASON r)
  {
   switch(r)
     {
      case PH_REASON_SPAWNED:          return("SPAWNED");
      case PH_REASON_PHASE_PASSED:     return("PHASE_PASSED");
      case PH_REASON_BLOWN:            return("BLOWN");
      case PH_REASON_DAILY_LOSS:       return("DAILY_LOSS");
      case PH_REASON_PAID:             return("PAID");
      case PH_REASON_RETRY_PURCHASED:  return("RETRY_PURCHASED");
      case PH_REASON_FUNDED_ACTIVATED: return("FUNDED_ACTIVATED");
      case PH_REASON_GRADUATED:        return("GRADUATED");
      case PH_REASON_TRADE:            return("TRADE");
      case PH_REASON_INSOLVENT:        return("INSOLVENT");
      default:                         return("-");
     }
  }

class CPortfolioReport
  {
private:
   bool     m_enabled;
   string   m_path;

   datetime m_evTime[];
   int      m_evAccountId[];
   string   m_evPhase[];
   string   m_evReason[];
   double   m_evBalance[];
   double   m_evHedgeDelta[];   // hedge P&L produced by THIS event (trades only)
   double   m_evHedgeBalance[]; // hedge account balance after it
   string   m_evNote[];
   int      m_count;

   //--- per-account-lineage settlement rows
   int      m_accId[];
   string   m_accPhase[];
   string   m_accOutcome[];
   double   m_accFee[];
   double   m_accHedge[];
   double   m_accPayout[];
   double   m_accNet[];
   int      m_accTrades[];
   double   m_accCost[];
   int      m_accCount;

   string Cell(const string v,const bool num,const string style) const
     {
      return("<Cell ss:StyleID=\""+style+"\"><Data ss:Type=\""
             +(num?"Number":"String")+"\">"+v+"</Data></Cell>");
     }

   string StyleForReason(const string reason) const
     {
      if(reason=="BLOWN" || reason=="DAILY_LOSS" || reason=="INSOLVENT") return("lossS");
      if(reason=="PHASE_PASSED" || reason=="PAID" || reason=="GRADUATED") return("winS");
      return("infoS");
     }

public:
   void Init(const bool enabled,const string path)
     {
      m_enabled=enabled; m_path=path; m_count=0; m_accCount=0;
      ArrayResize(m_accId,0); ArrayResize(m_accPhase,0); ArrayResize(m_accOutcome,0);
      ArrayResize(m_accFee,0); ArrayResize(m_accHedge,0); ArrayResize(m_accPayout,0);
      ArrayResize(m_accNet,0); ArrayResize(m_accTrades,0); ArrayResize(m_accCost,0);
      ArrayResize(m_evTime,0); ArrayResize(m_evAccountId,0);
      ArrayResize(m_evPhase,0); ArrayResize(m_evReason,0);
      ArrayResize(m_evBalance,0); ArrayResize(m_evNote,0);
      ArrayResize(m_evHedgeDelta,0); ArrayResize(m_evHedgeBalance,0);
     }

   //--- one row per account lineage: what it cost, what the hedge returned on
   //    it, what it paid out, and whether it settled at zero (blown) or at a
   //    profit (graduated). This is the per-lineage proof that the hedge is
   //    doing its job.
   void AddAccountRow(const int id,const string phase,const string outcome,
                      const double feePaid,const double hedgePnl,
                      const double payoutNet,const double net,
                      const int hedgeTrades,const double hedgeExecCost)
     {
      if(!m_enabled) return;
      int i=m_accCount;
      ArrayResize(m_accId,i+1);   ArrayResize(m_accPhase,i+1);
      ArrayResize(m_accOutcome,i+1); ArrayResize(m_accFee,i+1);
      ArrayResize(m_accHedge,i+1);   ArrayResize(m_accPayout,i+1);
      ArrayResize(m_accNet,i+1);
      ArrayResize(m_accTrades,i+1); ArrayResize(m_accCost,i+1);
      m_accId[i]=id; m_accPhase[i]=phase; m_accOutcome[i]=outcome;
      m_accFee[i]=feePaid; m_accHedge[i]=hedgePnl; m_accPayout[i]=payoutNet;
      m_accNet[i]=net;
      m_accTrades[i]=hedgeTrades; m_accCost[i]=hedgeExecCost;
      m_accCount++;
     }

   void LogEvent(const datetime t,const int accountId,const ENUM_PH_PHASE phase,
                 const ENUM_PH_REASON reason,const double balance,
                 const double hedgeDelta,const double hedgeBalance,const string note)
     {
      if(!m_enabled) return;
      int i=m_count;
      ArrayResize(m_evTime,i+1); ArrayResize(m_evAccountId,i+1);
      ArrayResize(m_evPhase,i+1); ArrayResize(m_evReason,i+1);
      ArrayResize(m_evBalance,i+1); ArrayResize(m_evNote,i+1);
      ArrayResize(m_evHedgeDelta,i+1); ArrayResize(m_evHedgeBalance,i+1);
      m_evTime[i]=t; m_evAccountId[i]=accountId;
      m_evPhase[i]=PhPhaseName(phase); m_evReason[i]=PhReasonName(reason);
      m_evBalance[i]=balance; m_evNote[i]=note;
      m_evHedgeDelta[i]=hedgeDelta; m_evHedgeBalance[i]=hedgeBalance;
      m_count++;
     }

   //--- writes the styled Excel/XML report: one row per lifecycle event,
   //    plus a KEY OUTPUTS summary block
   void WriteSummaryAndFlush(const SPortfolioConfig &cfg,const CHedgeAccount &hedge,
                              const int spawned,const int failed,const int reachedFunded,
                              const int graduated,const int stillActive,const double totalFeesPaid,
                              const double totalPayoutGross,const double totalPayoutNet,
                              const double bankStart,const double bankEnd,const double bankMin,
                              const double bankMaxDD,const bool insolvent,
                              const SPhEffectiveness &eff)
     {
      if(!m_enabled) return;
      int h=FileOpen(m_path,FILE_WRITE|FILE_TXT|FILE_ANSI|FILE_COMMON);
      if(h==INVALID_HANDLE)
        {
         PrintFormat("[PH] PortfolioReport: could not open %s for writing",m_path);
         return;
        }

      FileWriteString(h,
        "<?xml version=\"1.0\"?>\r\n"
        "<?mso-application progid=\"Excel.Sheet\"?>\r\n"
        "<Workbook xmlns=\"urn:schemas-microsoft-com:office:spreadsheet\"\r\n"
        " xmlns:ss=\"urn:schemas-microsoft-com:office:spreadsheet\">\r\n"
        "<Styles>\r\n"
        " <Style ss:ID=\"hdr\"><Font ss:Bold=\"1\" ss:Color=\"#FFFFFF\"/>"
        "<Interior ss:Color=\"#4472C4\" ss:Pattern=\"Solid\"/>"
        "<Alignment ss:Horizontal=\"Center\" ss:Vertical=\"Center\"/></Style>\r\n"
        " <Style ss:ID=\"winS\"><Interior ss:Color=\"#C6EFCE\" ss:Pattern=\"Solid\"/>"
        "<Font ss:Color=\"#006100\"/><Alignment ss:Horizontal=\"Center\"/></Style>\r\n"
        " <Style ss:ID=\"lossS\"><Interior ss:Color=\"#FFC7CE\" ss:Pattern=\"Solid\"/>"
        "<Font ss:Color=\"#9C0006\"/><Alignment ss:Horizontal=\"Center\"/></Style>\r\n"
        " <Style ss:ID=\"infoS\"><Interior ss:Color=\"#D9E1F2\" ss:Pattern=\"Solid\"/>"
        "<Alignment ss:Horizontal=\"Center\"/></Style>\r\n"
        " <Style ss:ID=\"sumT\"><Font ss:Bold=\"1\" ss:Size=\"12\" ss:Color=\"#FFFFFF\"/>"
        "<Interior ss:Color=\"#305496\" ss:Pattern=\"Solid\"/>"
        "<Alignment ss:Horizontal=\"Center\"/></Style>\r\n"
        " <Style ss:ID=\"sumL\"><Font ss:Bold=\"1\"/>"
        "<Interior ss:Color=\"#D9E1F2\" ss:Pattern=\"Solid\"/></Style>\r\n"
        " <Style ss:ID=\"sumV\"><Font ss:Bold=\"1\"/>"
        "<Interior ss:Color=\"#D9E1F2\" ss:Pattern=\"Solid\"/>"
        "<NumberFormat ss:Format=\"#,##0.00\"/>"
        "<Alignment ss:Horizontal=\"Center\"/></Style>\r\n"
        "</Styles>\r\n");

      //--- SUMMARY sheet
      FileWriteString(h,"<Worksheet ss:Name=\"Summary\"><Table ss:DefaultRowHeight=\"18\">\r\n");
      FileWriteString(h,"<Row ss:Height=\"24\"><Cell ss:MergeAcross=\"1\" ss:StyleID=\"sumT\">"
                        "<Data ss:Type=\"String\">PROP-FIRM HEDGE PORTFOLIO — KEY OUTPUTS</Data></Cell></Row>\r\n");

      string labs[38]=
        {
         "Firm / Program","Accounts Spawned","Accounts Failed (Blown)",
         "Accounts Reached Funded","Accounts Graduated (paid out, retired)",
         "Accounts Still Active","Total Fees Paid",
         "Total Payout Gross","Total Payout Net",
         "Hedge Net P&L","Hedge Recovery Credited","Hedge Insurance Cost Paid",
         "--- HEDGE EXECUTION COST ---",
         "Hedge Round Turns","Total Hedge Lots","Avg Lots / Hedge Trade",
         "Cost per Lot (round turn)","TOTAL EXECUTION COST",
         "Friction per Round Turn (lambda)",
         "--- HEDGE SIZING ---",
         "Hedge Ratio (1.0 = full cover)","Cost-Aware Sizing",
         "--- CAPITAL (one pooled bankroll) ---",
         "Bankroll Start","Bankroll End","Bankroll LOW POINT",
         "Max Drawdown","CAPITAL REQUIRED","Net Portfolio P&L",
         "--- HEDGE EFFECTIVENESS (vs not hedging) ---",
         "Settled Lineages","Measured Pass Rate",
         "Net WITH hedge","Net WITHOUT hedge","Cost of the insurance",
         "Low Point WITHOUT hedge",
         "BREAK-EVEN Pass Rate","VERDICT"
        };
      double netPortfolio=hedge.NetPnl()+totalPayoutNet-totalFeesPaid;
      // the low point is what the venture must be able to fund; if it dips
      // below zero the run is unfundable from that moment on
      double required=(bankMin<0)?bankStart-bankMin:bankStart;

      //--- Break-even pass rate p*: the rate at which hedging and not hedging
      //    have the same expectation per lineage.
      //        p.G  + (1-p).B   ==   p.G0 + (1-p).B0
      //    with G/B the measured hedged settlement of a pass/fail and G0/B0
      //    the same without the hedge. Below p* the hedge earns its keep;
      //    above it, failures are too rare to pay for the premium stream.
      int    settled=eff.nBlown+eff.nGraduated;
      double passRate=(settled>0)?(double)eff.nGraduated/settled:0.0;
      double spanH=eff.meanGradHedged-eff.meanBlownHedged;
      double spanU=eff.meanGradUnhedged-eff.meanBlownUnhedged;
      double den=spanH-spanU;
      double pStar=(MathAbs(den)>1.0e-9)?(eff.meanBlownUnhedged-eff.meanBlownHedged)/den:0.0;
      string verdict;
      if(settled<5)
         verdict="not enough settled lineages to judge";
      else if(eff.hedgedNet>=eff.unhedgedNet)
         verdict="HEDGE IS EARNING ITS KEEP at this pass rate";
      else
         verdict=StringFormat("hedge costs %.0f of profit; it only pays below a %.1f%% pass rate"
                              " - lower Hedge Ratio to trade cover for profit",
                              eff.unhedgedNet-eff.hedgedNet,pStar*100.0);

      string vals[38]=
        {
         cfg.firm.firmName+" / "+cfg.firm.programName,
         (string)spawned,(string)failed,(string)reachedFunded,(string)graduated,
         (string)stillActive,
         DoubleToString(totalFeesPaid,2),DoubleToString(totalPayoutGross,2),
         DoubleToString(totalPayoutNet,2),
         DoubleToString(hedge.NetPnl(),2),
         DoubleToString(hedge.TotalRecoveryCredited(),2),
         DoubleToString(hedge.TotalInsuranceCost(),2),
         "",
         (string)hedge.HedgeTradeCount(),
         DoubleToString(hedge.TotalLots(),2),
         DoubleToString(hedge.AvgLotsPerTrade(),3),
         DoubleToString(cfg.exec.costPerLotRoundTurn,2)
          +"  (spread "+DoubleToString(cfg.exec.spreadPoints*cfg.exec.pointValue,2)
          +" + slip "+DoubleToString(cfg.exec.slippagePerSide*2.0*cfg.exec.pointValue,2)
          +" + comm "+DoubleToString(cfg.exec.commissionRoundTurn,2)+")",
         DoubleToString(hedge.TotalExecCost(),2),
         DoubleToString(eff.lambdaMean*100.0,2)+"%  of each hedge payout ("
          +(string)eff.lambdaSamples+" samples)",
         "",
         DoubleToString(cfg.strategy.hedgeRatio,2),
         cfg.strategy.costAwareHedgeSizing?"ON  (K = sunk / (MLL% - friction))":"OFF (K = sunk / MLL%)",
         "",
         DoubleToString(bankStart,2),DoubleToString(bankEnd,2),
         DoubleToString(bankMin,2)+(insolvent?"  *** WENT NEGATIVE - RUN UNFUNDABLE ***":""),
         DoubleToString(bankMaxDD,2),
         DoubleToString(required,2)+(insolvent?"  (raise starting capital to this)":"  (start was enough)"),
         DoubleToString(netPortfolio,2),
         "",
         (string)settled,
         DoubleToString(passRate*100.0,1)+"%  ("+(string)eff.nGraduated+" passed / "
          +(string)eff.nBlown+" blown)",
         DoubleToString(eff.hedgedNet,2)
          +"   (fail "+DoubleToString(eff.meanBlownHedged,0)
          +" / pass "+DoubleToString(eff.meanGradHedged,0)+" per lineage)",
         DoubleToString(eff.unhedgedNet,2)
          +"   (fail "+DoubleToString(eff.meanBlownUnhedged,0)
          +" / pass "+DoubleToString(eff.meanGradUnhedged,0)+" per lineage)",
         DoubleToString(eff.unhedgedNet-eff.hedgedNet,2),
         DoubleToString(eff.unhedgedMin,2)
          +(eff.unhedgedMin<0?"  (unhedged run would have been unfundable)":""),
         DoubleToString(pStar*100.0,1)+"%  (hedge wins BELOW this pass rate)",
         verdict
        };
      for(int k=0;k<38;k++)
         FileWriteString(h,"<Row>"+Cell(labs[k],false,"sumL")+Cell(vals[k],false,"sumV")+"</Row>\r\n");
      FileWriteString(h,"</Table></Worksheet>\r\n");

      //--- ACCOUNTS sheet — per-lineage settlement. A blown lineage should
      //    land on ~0.00 (the hedge returned exactly what was sunk); a
      //    graduated one on ~+294 (payout minus the pass premiums and fee).
      FileWriteString(h,"<Worksheet ss:Name=\"Accounts\"><Table ss:DefaultRowHeight=\"18\">\r\n");
      // Hedge Trades / Exec Cost are the diagnosis columns: a lineage that
      // settles well short of its model value is almost always one whose
      // stages ground on for many trades, each paying friction while the
      // recovery it earns depends only on the NET move.
      string ah[9]={"Account","Final Phase","Outcome","Fee Paid","Hedge P&amp;L","Payout Net","NET RESULT",
                    "Hedge Trades","Exec Cost"};
      FileWriteString(h,"<Row ss:Height=\"24\">");
      for(int c=0;c<9;c++) FileWriteString(h,Cell(ah[c],false,"hdr"));
      FileWriteString(h,"</Row>\r\n");
      double sFee=0,sHedge=0,sPayout=0,sNet=0,sCost=0; int sTrades=0;
      for(int i=0;i<m_accCount;i++)
        {
         string st=(m_accNet[i]>0.005)?"winS":(m_accNet[i]<-0.005)?"lossS":"infoS";
         FileWriteString(h,"<Row>"
            +Cell((string)m_accId[i],true,st)
            +Cell(m_accPhase[i],false,st)
            +Cell(m_accOutcome[i],false,st)
            +Cell(DoubleToString(m_accFee[i],2),true,st)
            +Cell(DoubleToString(m_accHedge[i],2),true,st)
            +Cell(DoubleToString(m_accPayout[i],2),true,st)
            +Cell(DoubleToString(m_accNet[i],2),true,st)
            +Cell((string)m_accTrades[i],true,st)
            +Cell(DoubleToString(m_accCost[i],2),true,st)
            +"</Row>\r\n");
         sFee+=m_accFee[i]; sHedge+=m_accHedge[i];
         sPayout+=m_accPayout[i]; sNet+=m_accNet[i];
         sTrades+=m_accTrades[i]; sCost+=m_accCost[i];
        }
      FileWriteString(h,"<Row>"
         +Cell("TOTAL",false,"sumL")+Cell("",false,"sumL")+Cell("",false,"sumL")
         +Cell(DoubleToString(sFee,2),true,"sumV")
         +Cell(DoubleToString(sHedge,2),true,"sumV")
         +Cell(DoubleToString(sPayout,2),true,"sumV")
         +Cell(DoubleToString(sNet,2),true,"sumV")
         +Cell((string)sTrades,true,"sumV")
         +Cell(DoubleToString(sCost,2),true,"sumV")+"</Row>\r\n");
      FileWriteString(h,"</Table></Worksheet>\r\n");

      //--- EVENTS sheet — one row per account lifecycle event
      FileWriteString(h,"<Worksheet ss:Name=\"Events\"><Table ss:DefaultRowHeight=\"18\">\r\n");
      string heads[8]={"No","Time","Account","Phase","Reason","Acct Balance",
                       "Hedge P&amp;L","Hedge Balance"};
      FileWriteString(h,"<Row ss:Height=\"24\">");
      for(int c=0;c<8;c++) FileWriteString(h,Cell(heads[c],false,"hdr"));
      FileWriteString(h,Cell("Note",false,"hdr")+"</Row>\r\n");

      for(int i=0;i<m_count;i++)
        {
         string style=StyleForReason(m_evReason[i]);
         // colour the hedge cell by its own sign, independent of the row
         string hStyle=(m_evHedgeDelta[i]>0)?"winS":(m_evHedgeDelta[i]<0)?"lossS":style;
         FileWriteString(h,"<Row>"
            +Cell((string)(i+1),true,style)
            +Cell(TimeToString(m_evTime[i],TIME_DATE|TIME_MINUTES),false,style)
            +Cell((string)m_evAccountId[i],true,style)
            +Cell(m_evPhase[i],false,style)
            +Cell(m_evReason[i],false,style)
            +Cell(DoubleToString(m_evBalance[i],2),true,style)
            +Cell(DoubleToString(m_evHedgeDelta[i],2),true,hStyle)
            +Cell(DoubleToString(m_evHedgeBalance[i],2),true,style)
            +Cell(m_evNote[i],false,style)
            +"</Row>\r\n");
        }
      FileWriteString(h,"</Table></Worksheet>\r\n");

      FileWriteString(h,"</Workbook>\r\n");
      FileClose(h);
      PrintFormat("[PH] PortfolioReport: wrote %d events to Common/Files/%s",m_count,m_path);
     }
  };

#endif // PROP_HEDGE_PORTFOLIO_REPORT_MQH
