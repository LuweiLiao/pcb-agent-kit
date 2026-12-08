/*
 * 阻抗计算命令行：直接调用 KiCad 的 common/transline_calculations（GPLv3，和 KiCad 同许可）。
 *
 * 编成 DLL（transline.dll），Python 用 ctypes 调 transline_calc(argc, argv, out, outlen)，参数同下：
 *   ms   w h t er [mask_t mask_er]          外层单端（微带线）     -> Z0
 *   transline_cli cms  w s h t er [mask_t mask_er]        外层差分（耦合微带线） -> Zdiff Z0e Z0o
 *   transline_cli sl   w h a t er                         内层单端（带状线，a = 线到上参考面）
 *   transline_cli csl  w s h t er                         内层差分（耦合带状线，居中）
 * 单位 mm；h 是参考面之间（带状线）或线到参考面（微带线）的介质厚度。输出一行 json。
 * 加 --synth Z 时反算线宽（差分对给定 s 反算 w）。
 */
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <stdexcept>
#include <string>

#include <transline_calculations/coupled_microstrip.h>
#include <transline_calculations/coupled_stripline.h>
#include <transline_calculations/microstrip.h>
#include <transline_calculations/stripline.h>

using TCP = TRANSLINE_PARAMETERS;

static void common( TRANSLINE_CALCULATION_BASE& c, double er )
{
    c.GetParameterRef( TCP::EPSILONR ) = (er );
    c.GetParameterRef( TCP::TAND ) = (0.02 );
    c.GetParameterRef( TCP::SIGMA ) = (5.8e7 );
    c.GetParameterRef( TCP::RHO ) = (1.72e-8 );
    c.GetParameterRef( TCP::MUR ) = (1.0 );
    c.GetParameterRef( TCP::MURC ) = (1.0 );
    c.GetParameterRef( TCP::ROUGH ) = (0.0 );
    c.GetParameterRef( TCP::FREQUENCY ) = (1e9 );
    c.GetParameterRef( TCP::PHYS_LEN ) = (0.01 );
    c.GetParameterRef( TCP::H_T ) = (1.0 );
    c.GetParameterRef( TCP::DIELECTRIC_MODEL_SEL ) = (0.0 );
    c.GetParameterRef( TCP::EPSILONR_SPEC_FREQ ) = (1e9 );
}

static void mask( TRANSLINE_CALCULATION_BASE& c, int argc, char** argv, int i )
{
    if( argc > i + 1 && argv[i][0] != '-' )
    {
        c.GetParameterRef( TCP::SOLDERMASK_PRESENT ) = (1.0 );
        c.GetParameterRef( TCP::SOLDERMASK_THICKNESS ) = (atof( argv[i] ) * 1e-3 );
        c.GetParameterRef( TCP::SOLDERMASK_EPSILONR ) = (atof( argv[i + 1] ) );
        c.GetParameterRef( TCP::SOLDERMASK_TAND ) = (0.025 );
    }
    else
    {
        c.GetParameterRef( TCP::SOLDERMASK_PRESENT ) = (0.0 );
        c.GetParameterRef( TCP::SOLDERMASK_THICKNESS ) = (0.0 );
        c.GetParameterRef( TCP::SOLDERMASK_EPSILONR ) = (1.0 );
        c.GetParameterRef( TCP::SOLDERMASK_TAND ) = (0.0 );
    }
}

static char* g_out = nullptr;
static int   g_outLen = 0;

static void emit( const char* aFmt, ... )
{
    va_list ap;
    va_start( ap, aFmt );
    vsnprintf( g_out, g_outLen, aFmt, ap );
    va_end( ap );
}

static int calcImpl( int argc, char** argv );

extern "C" __declspec( dllexport ) int transline_calc( int argc, char** argv, char* aOut, int aOutLen )
{
    g_out = aOut;
    g_outLen = aOutLen;

    try
    {
        return calcImpl( argc, argv );
    }
    catch( const std::exception& e )
    {
        emit( "{\"error\": \"%s\"}", e.what() );
        return 1;
    }
}

static int calcImpl( int argc, char** argv )
{
    if( argc < 6 )
    {
        emit( "{\"error\": \"usage\"}" );
        return 2;
    }

    std::string kind = argv[1];
    double      synth = 0;

    for( int i = 1; i < argc - 1; i++ )
        if( !strcmp( argv[i], "--synth" ) )
            synth = atof( argv[i + 1] );

    auto mm = []( const char* s ) { return atof( s ) * 1e-3; };

    if( kind == "ms" )
    {
        MICROSTRIP c;
        common( c, atof( argv[5] ) );
        c.GetParameterRef( TCP::PHYS_WIDTH ) = (mm( argv[2] ) );
        c.GetParameterRef( TCP::H ) = (mm( argv[3] ) );
        c.GetParameterRef( TCP::T ) = (mm( argv[4] ) );
        mask( c, argc, argv, 6 );

        if( synth > 0 )
        {
            c.GetParameterRef( TCP::Z0 ) = (synth );
            c.Synthesize( SYNTHESIZE_OPTS::DEFAULT );
        }

        c.Analyse();
        emit( "{\"w\": %.5f, \"z0\": %.3f, \"eeff\": %.4f}\n", c.GetParameter( TCP::PHYS_WIDTH ) * 1e3,
                c.GetParameter( TCP::Z0 ), c.GetParameter( TCP::EPSILON_EFF ) );
    }
    else if( kind == "cms" )
    {
        COUPLED_MICROSTRIP c;
        common( c, atof( argv[6] ) );
        c.GetParameterRef( TCP::PHYS_WIDTH ) = (mm( argv[2] ) );
        c.GetParameterRef( TCP::PHYS_S ) = (mm( argv[3] ) );
        c.GetParameterRef( TCP::H ) = (mm( argv[4] ) );
        c.GetParameterRef( TCP::T ) = (mm( argv[5] ) );
        mask( c, argc, argv, 7 );

        if( synth > 0 )
        {
            c.GetParameterRef( TCP::Z_DIFF ) = (synth );
            c.Synthesize( SYNTHESIZE_OPTS::FIX_SPACING );
        }

        c.Analyse();
        emit( "{\"w\": %.5f, \"s\": %.5f, \"zdiff\": %.3f, \"z0e\": %.3f, \"z0o\": %.3f}\n",
                c.GetParameter( TCP::PHYS_WIDTH ) * 1e3, c.GetParameter( TCP::PHYS_S ) * 1e3,
                c.GetParameter( TCP::Z_DIFF ), c.GetParameter( TCP::Z0_E ), c.GetParameter( TCP::Z0_O ) );
    }
    else if( kind == "sl" )
    {
        STRIPLINE c;
        common( c, atof( argv[6] ) );
        c.GetParameterRef( TCP::PHYS_WIDTH ) = (mm( argv[2] ) );
        c.GetParameterRef( TCP::H ) = (mm( argv[3] ) );
        c.GetParameterRef( TCP::STRIPLINE_A ) = (mm( argv[4] ) );
        c.GetParameterRef( TCP::T ) = (mm( argv[5] ) );

        if( synth > 0 )
        {
            c.GetParameterRef( TCP::Z0 ) = (synth );
            c.Synthesize( SYNTHESIZE_OPTS::DEFAULT );
        }

        c.Analyse();
        emit( "{\"w\": %.5f, \"z0\": %.3f}\n", c.GetParameter( TCP::PHYS_WIDTH ) * 1e3,
                c.GetParameter( TCP::Z0 ) );
    }
    else if( kind == "csl" )
    {
        COUPLED_STRIPLINE c;
        common( c, atof( argv[6] ) );
        c.GetParameterRef( TCP::PHYS_WIDTH ) = (mm( argv[2] ) );
        c.GetParameterRef( TCP::PHYS_S ) = (mm( argv[3] ) );
        c.GetParameterRef( TCP::H ) = (mm( argv[4] ) );
        c.GetParameterRef( TCP::T ) = (mm( argv[5] ) );
        c.GetParameterRef( TCP::STRIPLINE_A ) = (mm( argv[4] ) / 2 );

        if( synth > 0 )
        {
            c.GetParameterRef( TCP::Z_DIFF ) = (synth );
            c.Synthesize( SYNTHESIZE_OPTS::FIX_SPACING );
        }

        c.Analyse();
        emit( "{\"w\": %.5f, \"s\": %.5f, \"zdiff\": %.3f}\n", c.GetParameter( TCP::PHYS_WIDTH ) * 1e3,
                c.GetParameter( TCP::PHYS_S ) * 1e3, c.GetParameter( TCP::Z_DIFF ) );
    }
    else
    {
        emit( "{\"error\": \"unknown kind\"}" );
        return 2;
    }

    return 0;
}
