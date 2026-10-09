//+------------------------------------------------------------------+
//|                                     Validate_PortfolioMath.mq5   |
//|  Standalone script — no market data needed. Feeds the portfolio  |
//|  engine synthetic win/loss sequences and checks the hedge math   |
//|  against hand-derived constants for Prop_hedge.xlsx's Phase-1    |
//|  numbers (Desktop\Prop_hedge.xlsx, as reviewed): Target 8%,      |
//|  MLL 10%, 3 full losses to fail -> riskPct = 10/3% exact, and    |
//|  the daily stop is ONE full loss (= riskPct).                     |
//|    Hedge/% = sunk/MLL% = 600/10 = $60 per 1%                      |
//|    3 full losses -> hedge +600.00  (= the fee: failing costs $0)  |
//|    straight run to +8% -> hedge -480.00  (sheet row 11)           |
//|  Also confirms: (a) the daily stop ignores a second same-day      |
//|  trade, (b) attempts stay strictly SEQUENTIAL, (c) the sheet's    |
//|  fail-costs-nothing invariant holds at every phase, and (d) the   |
//|  hedge disarms once payouts retire the sunk cost.                 |
//|  These check the SHEET's frictionless math, so every test forces  |
//|  spread/slippage/commission to zero regardless of the defaults.   |
//|  Run from the MT5 terminal: attach to any chart (Scripts tab).   |
//+------------------------------------------------------------------+
#property strict
#property script_show_inputs

#include "../Include/PortfolioConfig.mqh"
#include "../Include/PortfolioManager.mqh"

double g_tol=0.05; // absolute $ tolerance for the PASS/FAIL checks

void Check(const string label,const double got,const double want)
  {
   bool ok=(MathAbs(got-want)<=g_tol);
   PrintFormat("[%s] %s: got=%.4f want=%.4f  (tol=%.2f)",
               ok?"PASS":"FAIL",label,got,want,g_tol);
  }

void CheckInt(const string label,const int got,const int want)
  {
   PrintFormat("[%s] %s: got=%d want=%d",got==want?"PASS":"FAIL",label,got,want);
  }

datetime Day(const int d,const int h) { return(D'2026.01.01 00:00'+d*86400+h*3600); }

void OnStart()
  {
   Print("=== Prop_Hedge portfolio math validation ===");

   //--- TEST A: MLL + DLL together, single lineage (autoRetry=false).
   //    Schedule (day,hour): (0,0) loss1, (0,1) loss2 [DLL halts P1 for the
   //    rest of day 0: 2 full losses = 6.67% daily >= 5%], (0,2) a 3rd
   //    SAME-DAY attempt that must be silently ignored (halted), (1,0) the
   //    real 3rd loss on day 1 -> drawdown 9.999% blows the account (F=3).
   //    Expect: hedge net P&L = 618.00 from exactly 3 applied losses (the
   //    ignored same-day attempt must NOT have added a 4th hedge event).
     {
      SPortfolioConfig cfg=DefaultPortfolioConfig();
      cfg.sim.autoRetryAfterFail=false;
      cfg.exec.spreadPoints=0; cfg.exec.slippagePerSide=0; cfg.exec.commissionRoundTurn=0;
      cfg.exec.swapPerTrade=0; cfg.exec.otherFixedCost=0;
      ResolveExecCost(cfg.exec);
      ResolveStages(cfg);

      CPortfolioManager pm;
      pm.Init(cfg,false,"");
      pm.Spawn(Day(0,0),false);

      pm.OnTradeClosed(-1.0,1.0,1.0,Day(0,0)); // loss 1 - applied, ONE full loss ends the day

      double hedgeBeforeIgnored=pm.HedgeNetPnl();
      pm.OnTradeClosed(-1.0,1.0,1.0,Day(0,1)); // same-day attempt #2 - must be IGNORED (halted)
      double hedgeAfterIgnored=pm.HedgeNetPnl();
      Check("TEST A same-day 2nd attempt does not move hedge P&L",hedgeAfterIgnored,hedgeBeforeIgnored);
      CheckInt("TEST A still 0 failed before day 1",pm.TotalFailed(),0);

      pm.OnTradeClosed(-1.0,1.0,1.0,Day(1,0)); // day 1: loss 2
      pm.OnTradeClosed(-1.0,1.0,1.0,Day(2,0)); // day 2: loss 3 -> MLL reached, blows

      PrintFormat("TEST A: spawned=%d failed=%d hedgeNetPnl=%.4f",
                  pm.TotalSpawned(),pm.TotalFailed(),pm.HedgeNetPnl());
      // K = sunk/MLL% = 600/10 = $60 per 1%; each full loss (3.3333%) pays
      // $200, so 3 of them return exactly the $600 fee -> failing costs $0.
      Check("TEST A hedge net P&L (3 applied full losses)",pm.HedgeNetPnl(),600.00);
      Check("TEST A INVARIANT blow-up returns exactly the fee",pm.HedgeNetPnl(),600.00);
      CheckInt("TEST A failed-account count",pm.TotalFailed(),1);
     }

   //--- TEST B: one trade that jumps straight to the 8% target should debit
   //    the hedge exactly -620.20 (K=72.9 with the exact riskPct=10/3%; see
   //    header derivation) — the single-shot "insurance cost if the stage
   //    is instead won" case.
     {
      SPortfolioConfig cfg=DefaultPortfolioConfig();
      cfg.sim.autoRetryAfterFail=false;
      cfg.exec.spreadPoints=0; cfg.exec.slippagePerSide=0; cfg.exec.commissionRoundTurn=0;
      cfg.exec.swapPerTrade=0; cfg.exec.otherFixedCost=0;
      ResolveExecCost(cfg.exec);
      ResolveStages(cfg);

      CPortfolioManager pm;
      pm.Init(cfg,false,"");
      pm.Spawn(Day(0,0),false);

      double R=cfg.stages[PH_PHASE_1].targetPct/cfg.stages[PH_PHASE_1].riskPct; // 0.08/(10/3 %)
      pm.OnTradeClosed(R,1.0,1.0,Day(0,0));

      PrintFormat("TEST B: R=%.6f hedgeNetPnl=%.4f",R,pm.HedgeNetPnl());
      // +8% on the account costs the hedge K x 8 = 60 x 8 = $480 = the
      // sheet's Total_Balance_Pass for P1 (row 11).
      Check("TEST B hedge net P&L (PASS cost, sheet row 11)",pm.HedgeNetPnl(),-480.00);
     }

   //--- TEST C: SEQUENTIAL retries across a DLL-lengthened blow schedule.
   //    autoRetryAfterFail=true. Each fresh attempt gets its own daily-halt
   //    state (StartStage() resets it), so attempt #2 can still take losses
   //    on the same calendar day attempt #1 just blew on. Exact schedule
   //    (day,hour), hand-derived in Python and reproduced here:
   //      (0,0) (0,1)            -> attempt #1: 2 losses, DLL halts day 0
   //      (1,0)                  -> attempt #1's 3rd loss: BLOWN, #2 spawns
   //      (1,1) (1,2)            -> attempt #2: 2 losses, DLL halts day 1
   //      (2,0)                  -> attempt #2's 3rd loss: BLOWN, #3 spawns
   //    Expect: 3 attempts spawned, 2 failed, hedge net = 1236.00 (2x618),
   //    and Spawn() must refuse every mid-sequence concurrent attempt.
     {
      SPortfolioConfig cfg=DefaultPortfolioConfig();
      cfg.sim.autoRetryAfterFail=true;
      cfg.exec.spreadPoints=0; cfg.exec.slippagePerSide=0; cfg.exec.commissionRoundTurn=0;
      cfg.exec.swapPerTrade=0; cfg.exec.otherFixedCost=0;
      ResolveExecCost(cfg.exec);
      ResolveStages(cfg);

      CPortfolioManager pm;
      pm.Init(cfg,false,"");
      pm.Spawn(Day(0,0),false); // attempt #1

      // one full loss per day, so each attempt needs 3 losing DAYS:
      //   (0,0)(1,0)(2,0) -> attempt #1 blows on day 2, #2 spawns
      //   (2,1)(3,0)(4,0) -> attempt #2 blows on day 4, #3 spawns
      int    sd[6]={0,1,2,2,3,4};
      int    sh[6]={0,0,0,1,0,0};
      for(int i=0;i<6;i++)
        {
         datetime t=Day(sd[i],sh[i]);
         int rejected=pm.Spawn(t,false);
         if(rejected!=-1)
            PrintFormat("[FAIL] TEST C: Spawn() allowed a concurrent attempt at trade %d",i);
         pm.OnTradeClosed(-1.0,1.0,1.0,t);
        }

      PrintFormat("TEST C: spawned=%d failed=%d activeNow=%d hedgeNetPnl=%.4f",
                  pm.TotalSpawned(),pm.TotalFailed(),pm.ActiveCountPublic(),pm.HedgeNetPnl());
      CheckInt("TEST C total attempts spawned (sequential chain)",pm.TotalSpawned(),3);
      CheckInt("TEST C failed attempts",pm.TotalFailed(),2);
      CheckInt("TEST C active count never exceeds 1",pm.ActiveCountPublic(),1);
      Check("TEST C hedge net P&L (2 full blow cycles)",pm.HedgeNetPnl(),1200.00);
     }

   //--- TEST D: the sheet's core INVARIANT. Prop_hedge.xlsx sizes the hedge so
   //    that Hedge/% x MLL% == the cumulative sunk cost, i.e. blowing an
   //    account at ANY phase nets exactly $0 after the hedge pays out. Walk
   //    P1 -> P2 -> Funded and assert Hedge/%, PASS cost and FAIL gain match
   //    the sheet's own numbers at every stage:
   //      P1     K=60   PASS 480   FAIL 600   (sunk 600)
   //      P2     K=108  PASS 540   FAIL 1080  (sunk 1080)
   //      Funded K=162  PASS 486   FAIL 1620  (sunk 1620)
     {
      SPortfolioConfig cfg=DefaultPortfolioConfig();
      cfg.exec.spreadPoints=0; cfg.exec.slippagePerSide=0; cfg.exec.commissionRoundTurn=0;
      cfg.exec.swapPerTrade=0; cfg.exec.otherFixedCost=0;
      ResolveExecCost(cfg.exec);
      ResolveStages(cfg);

      CFirmAccount acc;
      acc.Init(1,Day(0,0));
      acc.AddFee(cfg.firm.challengeFee);

      int    phases[3]={PH_PHASE_1,PH_PHASE_2,PH_PHASE_FUNDED};
      string names[3] ={"P1","P2","Funded"};
      double wantK[3] ={60.0,108.0,162.0};
      double wantPass[3]={480.0,540.0,486.0};
      double wantFail[3]={600.0,1080.0,1620.0};

      for(int i=0;i<3;i++)
        {
         ENUM_PH_PHASE ph=(ENUM_PH_PHASE)phases[i];
         double sunkIn=acc.AccruedSunkCost();
         acc.StartStage(ph,cfg,sunkIn,Day(0,0));

         double K=acc.HedgePerPercent();
         double passCost=acc.PassHedgeCost();
         double failGain=K*cfg.stages[ph].maxLossPct*100.0;

         PrintFormat("TEST D %s: sunk=%.2f K=%.2f/1%% PASS=%.2f FAIL=%.2f",
                     names[i],sunkIn,K,passCost,failGain);
         Check("TEST D "+names[i]+" Hedge/% (sheet row 10)",K,wantK[i]);
         Check("TEST D "+names[i]+" PASS cost (sheet row 11)",passCost,wantPass[i]);
         Check("TEST D "+names[i]+" FAIL gain (sheet row 12)",failGain,wantFail[i]);
         // the invariant itself: a blow-up returns exactly what was sunk
         Check("TEST D "+names[i]+" INVARIANT fail-gain == sunk cost",failGain,sunkIn);

         acc.AddPassHedgeCost(); // carry this stage's PASS cost into the next
        }

      // full successful journey: -fee -480 -540 -486 + payout(3000*0.8) = +294
      double cumCost=-cfg.firm.challengeFee-wantPass[0]-wantPass[1]-wantPass[2];
      double payout=cfg.firm.accountSize*cfg.stages[PH_PHASE_FUNDED].targetPct
                    *cfg.stages[PH_PHASE_FUNDED].splitPct;
      Check("TEST D full-journey Net_Profit (sheet G2)",payout+cumCost,294.00);
     }

   //--- TEST E: the hedge must SWITCH ITSELF OFF once payouts have retired
   //    everything sunk. Without this, repeated Funded profit-locks compound
   //    the sunk ledger (measured 1.3x per lock) and the hedge bleeds forever
   //    on an account that is actually winning - the defect that produced the
   //    -$76,717 insurance cost in the first live run.
     {
      SPortfolioConfig cfg=DefaultPortfolioConfig();
      cfg.exec.spreadPoints=0; cfg.exec.slippagePerSide=0; cfg.exec.commissionRoundTurn=0;
      cfg.exec.swapPerTrade=0; cfg.exec.otherFixedCost=0;
      ResolveExecCost(cfg.exec);
      ResolveStages(cfg);

      CFirmAccount acc;
      acc.Init(1,Day(0,0));
      acc.AddFee(cfg.firm.challengeFee);
      acc.StartStage(PH_PHASE_1,cfg,acc.AccruedSunkCost(),Day(0,0));
      acc.AddPassHedgeCost();                               // P1 passed
      acc.StartStage(PH_PHASE_2,cfg,acc.AccruedSunkCost(),Day(1,0));
      acc.AddPassHedgeCost();                               // P2 passed
      acc.StartStage(PH_PHASE_FUNDED,cfg,acc.AccruedSunkCost(),Day(2,0));

      double net=cfg.firm.accountSize*cfg.stages[PH_PHASE_FUNDED].targetPct
                 *cfg.stages[PH_PHASE_FUNDED].splitPct;
      Check("TEST E Funded Hedge/% before any payout",acc.HedgePerPercent(),162.00);

      // mirrors PortfolioManager: every lock pays the PASS premium, but the
      // payout is credited ONLY on the first one (that is the only payout that
      // ever gets scheduled - the account graduates when it lands)
      for(int lock=1;lock<=5;lock++)
        {
         acc.AddPassHedgeCost();
         if(lock==1) acc.ReduceSunkCostByPayout(net);
         acc.StartStage(PH_PHASE_FUNDED,cfg,acc.AccruedSunkCost(),Day(2+lock,0));
         PrintFormat("TEST E lock %d: sunk=%.2f K=%.2f/1%%",
                     lock,acc.AccruedSunkCost(),acc.HedgePerPercent());
        }
      Check("TEST E hedge disarms after payouts retire the sunk cost",acc.HedgePerPercent(),0.00);
     }

   Print("=== validation complete ===");
  }
