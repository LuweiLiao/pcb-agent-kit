@echo off
call "%VS_VCVARS64%" >nul || exit /b 1
set S=%KICAD_SRC%\common\transline_calculations
cl /nologo /O2 /MT /D_USE_MATH_DEFINES /EHsc /std:c++20 /utf-8 /I %KICAD_SRC%\common /LD transline_cli.cpp %S%\transline_calculation_base.cpp %S%\microstrip.cpp %S%\coupled_microstrip.cpp %S%\stripline.cpp %S%\coupled_stripline.cpp %S%\dielectric_djordjevic_sarkar.cpp /Fe:transline.dll
