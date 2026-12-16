@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul

rem 機能　Python と Git で取引データの差分だけをアップロードします。
rem 引数　省略時は差分処理、--check は確認のみ、--full は全件再照合です（文字列）。
rem 返り値　終了コード（整数）。成功は 0、処理失敗は 1、起動・引数エラーは 2 です。
if not defined OSE_PAUSE set "OSE_PAUSE=1"
set "OSE_EXITCODE=2"
set "OSE_OPTION="
if /i "%~1"=="--check" set "OSE_OPTION=--check"
if /i "%~1"=="--full" set "OSE_OPTION=--full"
if not "%~1"=="" if not defined OSE_OPTION goto :usage
if not "%~2"=="" goto :usage
pushd "%~dp0" || (
    echo このファイルのあるフォルダーを開けません。
    goto :finish
)

rem ----------------------------------------
set "OSE_SCRIPTS=.agents\skills\upload-ose-data\scripts"
for %%F in (.git %OSE_SCRIPTS%\prepare_data.py %OSE_SCRIPTS%\upload_data.py) do (
    if not exist "%%F" (
        echo 必要な項目が見つかりません。%%F
        goto :cleanup
    )
)
git rev-parse --show-toplevel || (
    echo Git とリポジトリの配置を確認してください。
    goto :cleanup
)
python -X utf8 -c "import sys; sys.exit(sys.version_info < (3, 10))" || (
    echo Python 3.10 以降を python コマンドで実行できるようにしてください。
    goto :cleanup
)

rem ----------------------------------------
python -B -X utf8 -u "%OSE_SCRIPTS%\upload_data.py" %OSE_OPTION%
set "OSE_EXITCODE=%ERRORLEVEL%"

rem ----------------------------------------
:cleanup
popd
goto :finish

:usage
echo 使い方　UploadData.cmd [--check または --full]

:finish
if "%OSE_PAUSE%"=="1" pause
exit /b %OSE_EXITCODE%
