@echo off
rem Task Scheduler "QuantDex Daily" wrapper, staged (D-090/D-101/D-124):
rem   1) 02b --skip-minute   daily bars + indexes, CSI300 pool (fast)
rem   2) 10 --skip-update   enabled shadow accounts + combined mail  <-- mail goes out here
rem   2b) 64 --daily        no-threshold mainboard bars (D-124/A, after the mail)
rem   3) 02b --minute-only  5-minute bars (10-40 min; off the mail critical path)
rem   4) 05/06/62           backtest artifacts refresh (D-117)
rem D-101: every stage now logs a dated header - the old undated log made it
rem impossible to tell whether the 19:00 task even fired on a missed day.
rem ASCII-only on purpose: UTF-8 Chinese text in .bat files misparses on cp936
rem consoles (non-deterministic line merging; cost us a silent startup failure).
call "%~dp0_bootstrap.bat"
if errorlevel 1 exit /b 1
rem Unified UTF-8 logs (Chinese would garble otherwise; fixed 2026-10-26)
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
rem ===== D-101: dated stage headers (grep "STAGE" to audit when runs happened) =====
echo ===== STAGE 1/3 daily-bars start %date% %time% >> data\store\logs\daily_run.log
"%PY%" scripts\02b_update_pit.py --skip-minute >> data\store\logs\daily_run.log 2>&1
set RC_DATA=%ERRORLEVEL%
echo ===== STAGE 2/3 pipeline+mail start %date% %time% RC_DATA=%RC_DATA% >> data\store\logs\daily_run.log
"%PY%" scripts\10_daily_run.py --skip-update >> data\store\logs\daily_run.log 2>&1
set RC_MAIL=%ERRORLEVEL%
rem D-124/A (2026-12-08, user choice A): daily bars for the no-threshold mainboard
rem pool (~2300 symbols not covered by STAGE 1). Mail is already out, so this cannot
rem delay it. ST flags are NOT refreshed here - run 61 --mainboard weekly/monthly.
echo ===== STAGE 2b/4 mainboard-bars start %date% %time% RC_MAIL=%RC_MAIL% >> data\store\logs\daily_run.log
"%PY%" scripts\64_fetch_mainboard.py --daily >> data\store\logs\daily_run.log 2>&1
set RC_MB=%ERRORLEVEL%
echo ===== STAGE 2b/4 mainboard-bars done %date% %time% RC_MB=%RC_MB% >> data\store\logs\daily_run.log
echo ===== STAGE 3/3 minute-bars start %date% %time% RC_MAIL=%RC_MAIL% >> data\store\logs\daily_run.log
rem stage 3: 5-minute bars; failure here must NOT mask a successful mail run
"%PY%" scripts\02b_update_pit.py --minute-only >> data\store\logs\daily_run.log 2>&1
echo ===== STAGE 3/3 minute-bars done %date% %time% RC_MINUTE=%ERRORLEVEL% >> data\store\logs\daily_run.log
rem stage 4 (D-117): refresh backtest artifacts (05/06 x3 strategies, ~3.5 min, offline)
rem so the backtest panel never goes stale again; --no-archive avoids experiment spam
rem D-119: 62 also runs here - the preflight panel's "budget replay" reads its artifact
echo ===== STAGE 4/4 backtest-refresh start %date% %time% >> data\store\logs\daily_run.log
for %%S in (corrected dividend topkdrop) do (
  "%PY%" scripts\05_portfolio_backtest.py 000300 50 20 %%S --no-archive >> data\store\logs\daily_run.log 2>&1
  "%PY%" scripts\06_walkforward.py 000300 %%S --no-archive >> data\store\logs\daily_run.log 2>&1
  "%PY%" scripts\62_mini_budget_replay.py %%S >> data\store\logs\daily_run.log 2>&1
)
rem D-125: live/candidates now use the mainboard pool (00/60); refresh its 05
rem artifacts and the two-pool comparison daily. 06/62 for mainboard stay manual
rem or weekly (too slow for the nightly chain).
for %%S in (corrected dividend topkdrop) do (
  "%PY%" scripts\05_portfolio_backtest.py 000300 50 20 %%S --universe mainboard --no-archive >> data\store\logs\daily_run.log 2>&1
)
"%PY%" scripts\65_universe_compare.py 50 20 corrected >> data\store\logs\daily_run.log 2>&1
echo ===== STAGE 4/4 backtest-refresh done %date% %time% RC_BT=%ERRORLEVEL% >> data\store\logs\daily_run.log
if not "%RC_MAIL%"=="0" exit /b %RC_MAIL%
if not "%RC_DATA%"=="0" exit /b %RC_DATA%
if not "%RC_MB%"=="0" exit /b %RC_MB%
exit /b 0
