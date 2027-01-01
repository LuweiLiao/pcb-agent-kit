"""EDA-agnostic, zero-trust PCB placement auditor and side-by-side comparison renderer.

Provides strictly read-only geometric auditing and headless PNG visualization across
four quantitative dimensions (with zero auto-placement or auto-routing mutation):

1. **Hard Mechanical Zero-Collision (``mechanical``)**:
   same-side 2D courtyard/body overlaps, optional 3D body overlaps (via ``body_3d``),
   out-of-board protrusions (distinguishing intentional edge-connector overhang as
   ``info``), mounting-hole / NPTH screw-head keepout intrusions, and component
   keepout / internal cutout intrusions.
2. **Routability Metrics (``routability``)**:
   category-weighted HPWL (``diff_pair``, ``clock``, ``analog``, ``power``, ``signal``;
   global GND planes tracked separately), Prim-MST ratsnest crossing count via Shapely
   ``STRtree``, per-side occupancy density, and tight rework spacing gaps.
3. **Hardware Engineering Partitioning (``engineering``)**:
   connector edge alignment and exit-corridor blocking, decoupling capacitor proximity
   to paired IC power pins, crystal/clock proximity to paired IC / edge / switching
   power, RF/analog-to-switching-power isolation, and power-chain flow monotonicity.
4. **Reference Delta Comparison (``vs_reference``)**:
   optional side-by-side metric ratios and deltas against a human reference board.

All coordinates follow canonical ``pcbtwin`` ``board.json`` conventions (mm, +Y up).
"""
from __future__ import annotations

import collections
import math
import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from shapely.affinity import rotate
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union
from shapely.strtree import STRtree

from pcbtwin.checks._geom import (
    _transform_pad_poly,
    effective_pad_geoms,
    is_power_or_gnd_net,
    resolve_comp_pose,
    transform_local_points,
)
from pcbtwin.checks.body_3d import (
    _normalize_body_entry,
    check_body_collisions,
    is_component_dnp,
    transform_body_to_board,
)
from pcbtwin.checks.diff_pair import auto_detect_diff_pairs
from pcbtwin.core.route_check import is_gnd_plane_net

# Functional zone palette for dark-slate engineering rendering (hex RGB)
ZONE_PALETTE: dict[str, str] = {
    "CONNECTOR": "#38BDF8",
    "POWER_SW": "#F97316",
    "MCU_DIG": "#818CF8",
    "ANALOG_SENS": "#2DD4BF",
    "RF": "#E879F9",
    "CLOCK": "#FACC15",
    "HMI_DISPLAY": "#22D3EE",
    "DECAP": "#4ADE80",
    "MOUNTING": "#94A3B8",
    "PASSIVE": "#CBD5E1",
}

ZONE_ORDER: tuple[str, ...] = (
    "CONNECTOR",
    "POWER_SW",
    "MCU_DIG",
    "ANALOG_SENS",
    "RF",
    "CLOCK",
    "HMI_DISPLAY",
    "DECAP",
    "MOUNTING",
    "PASSIVE",
)

HPWL_WEIGHTS: dict[str, float] = {
    "diff_pair": 2.5,
    "clock": 2.5,
    "analog": 2.0,
    "power": 1.5,
    "signal": 1.0,
}

# Component reference & metadata regexes
_REF_PREFIX_RE = re.compile(r"^([A-Za-z]+)")
_MOUNTING_REF_RE = re.compile(r"^(?:MH|MTG|SCREW|HOLE|NPTH|M[2-6])(?:\d|_|$)", re.IGNORECASE)
_H_MOUNTING_REF_RE = re.compile(r"^H\d+$", re.IGNORECASE)
_MOUNTING_PKG_RE = re.compile(r"(?:MOUNT|MHOLE|SCREW|STANDOFF|NPTH|HOLE_M[2-6]|^M[2-6](?:$|[_-]))", re.IGNORECASE)

_ENCLOSURE_SHIELD_REF_RE = re.compile(r"^(?:SH|SHD|SHIELD|HS|HEATSINK)(?:\d|_|$)", re.IGNORECASE)
_ENCLOSURE_SHIELD_PKG_RE = re.compile(r"(?:SHIELD|RF.?CAN|HEATSINK|HEAT.?SINK)", re.IGNORECASE)
_TP_FID_REF_RE = re.compile(r"^(?:TP|FID|MARK|MK)(?:\d|_|$)", re.IGNORECASE)
_TP_FID_PKG_RE = re.compile(r"(?:TEST.?POINT|FIDUCIAL)", re.IGNORECASE)

_CONNECTOR_REF_RE = re.compile(
    r"^(?:J|CN|CON|CONN|USB|HDMI|RJ|SMA|BT|BTN|KEY|SW|TYPEC|FPC|FFC|SD|TF|SIM)(?:\d|_|$)|^P(?:\d|_|$)",
    re.IGNORECASE,
)
_RF_COAX_PKG_RE = re.compile(
    r"(?:(?:BW)?SMA[-_]?(?:SMD|TH|KE|JW|RP|RA|PCB|EDGE|JACK|PLUG|CONN)"
    r"|(?:CONN|RF|COAX)[-_A-Z0-9]*SMA"
    r"|(?<![A-Za-z0-9])(?:MMCX|MCX|BNC|TNC|U\.?FL|IPEX|IPX)(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_DIODE_PKG_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:SMA[FJ]?|SMB[FJ]?|SMC[FJ]?|DO-?214[A-Z0-9]*|SOD-?\d+[A-Z]*|MELF|MINIMELF)(?:$|[^A-Za-z0-9])",
    re.IGNORECASE,
)
_BARE_SMA_RE = re.compile(r"(?<![A-Za-z0-9])SMA(?![A-Za-z])", re.IGNORECASE)
_CONNECTOR_PKG_RE = re.compile(
    r"(?:CONN|HDR|HEADER|USB|TYPE.?C|HDMI|RJ45|RJ11|"
    r"(?:BW)?SMA[-_]?(?:SMD|TH|KE|JW|RP|RA|PCB|EDGE|JACK|PLUG|CONN)|"
    r"(?:CONN|RF|COAX)[-_A-Z0-9]*SMA|"
    r"(?<![A-Za-z0-9])(?:MMCX|MCX|BNC|TNC|U\.?FL|IPEX|IPX)(?![A-Za-z0-9])|"
    r"FPC|FFC|TERMINAL|"
    r"SOCKET|PLUG|JACK|XT30|XT60|JST|GH1\.25|SH1\.0|PH2\.0|XH2\.54|PIN.?HDR|"
    r"SWITCH|TACT|PUSH.?BTN|KEY_|BATTERY|BAT.?HOLD|SD.?CARD|SIM.?CARD|"
    r"(?<![A-Za-z0-9])(?:TF[-_ ]?(?:SMD|PUSH|CARD|SLOT|CONN|HOLDER|\d+P)|MICRO[-_ ]?SD)(?![A-Za-z0-9])|"
    r"EDGE.?CONN)",
    re.IGNORECASE,
)
_CLOCK_REF_RE = re.compile(r"^(?:Y|XTAL|OSC)(?:\d|_|$)|^X(?:\d|_|$)", re.IGNORECASE)
_CLOCK_META_RE = re.compile(r"(?:XTAL|CRYSTAL|OSCILLATOR|TCXO|VCXO|RESONATOR|MEMS.?OSC|\bOSC\b)", re.IGNORECASE)
_CLOCK_NET_RE = re.compile(
    r"(?:^|[_-])(?:OSC|XTAL|CLK|SCLK|BCLK|MCLK|LRCLK|PCLK|HCLK|SYSCLK|REFCLK|SWCLK|TCK|HSE|LSE)(?:$|[-_\d])",
    re.IGNORECASE,
)

_RF_REF_RE = re.compile(r"^(?:ANT|RF|BAL|FL)(?:\d|_|$)", re.IGNORECASE)
_RF_META_RE = re.compile(
    r"(?:ANTENNA|\bANT\b|BALUN|\bLNA\b|SUBGHZ|WIFI|WI-FI|\bBLE\b|LORA|ZIGBEE|"
    r"ESP32|NRF5\d|SX12\d\d|CC11\d\d|CC26\d\d|RF.?MOD|GPS|GNSS|UWB|2\.4G|5\.8G)",
    re.IGNORECASE,
)
_RF_NET_RE = re.compile(
    r"(?:^|[_-])(?:RF|ANT|LNA|WIFI|SUBGHZ|BLE|LORA|ZIGBEE|BT)(?:$|[-_\d])",
    re.IGNORECASE,
)

_CTRL_SUFFIX_RE = re.compile(
    r"(?:^|[_-])(?:EN|DIS|DET|MON|SEL|RST|RESET|CTRL|CTL|SENSE|SNS|FAULT|FLT|FLAG|"
    r"PG|OK|STAT|STATUS|SHDN|ON|OFF|INT|NINT|IRQ|RDY|ALERT|LED|MODE|CFG|TX|RX)(?:$|[_-])",
    re.IGNORECASE,
)

_POWER_SW_NET_RE = re.compile(
    r"(?:^|[_-])(?:SW|LX|PHASE|PH|BST|BOOT|VSW|SWITCH|DRVH|DRVL|ISW|GATE|DRV|PWMH|PWML|HDRV|LDRV|BUCK|BOOST)(?:$|[-_\d])",
    re.IGNORECASE,
)
_POWER_RAIL_INPUT_NET_RE = re.compile(
    r"(?:^|[_-])(?:VIN|VBUS|VBAT|VPWR|DCBUS|AC|HV|V_IN|VSYS)(?:$|[-_\d])",
    re.IGNORECASE,
)
_POWER_IC_META_RE = re.compile(
    r"(?:BUCK|BOOST|SMPS|PMIC|DCDC|DC.?DC|SWITCHER|TPS5\d|TPS6\d|TPS8\d{4}|TLV6[12]\d|LTM\d{4}|"
    r"(?<![A-Za-z0-9])USIP[-_ ]?8(?![A-Za-z0-9])|LM25|LM26|MP15|MP23|"
    r"SY8\d|XL4\d|MT36|RT8\d|SCT2\d|IP23|IP53|BQ2\d|DRV8\d|MOSFET|IRF\d|AO34|SI23|"
    r"GATE.?DRV|HALF.?BRIDGE|H.?BRIDGE|RECTIF)",
    re.IGNORECASE,
)
_SMPS_META_RE = re.compile(
    r"(?:BUCK|BOOST|SMPS|PMIC|DCDC|DC.?DC|SWITCHER|RECTIF)",
    re.IGNORECASE,
)
_SMALL_SIGNAL_FET_PKG_RE = re.compile(
    r"(?:SOT-?23|SOT-?323|SOT-?363|SOT-?523|SOT-?563|SOT-?666|SC-?70|SC-?89|"
    r"DFN1006|DFN1010|DFN1212|DFN1616|WDFN-?6)",
    re.IGNORECASE,
)
_POWER_FET_META_RE = re.compile(
    r"(?:IRF\d|AO34|SI23|BSC\d|NVMFS|TO-?220|TO-?252|TO-?263|DPAK|D2PAK|"
    r"DFN5X6|PDFN|SO-?8|SOP-?8|POWER.?MOS|HALF.?BRIDGE|H.?BRIDGE|SMPS|BUCK|BOOST)",
    re.IGNORECASE,
)
_LDO_META_RE = re.compile(
    r"(?:\bLDO\b|AMS1117|LM1117|LD1117|NCP1117|TLV1117|AZ1117|REG1117|"
    r"LP2992|LP2985|LP5907|TPS7A|TPS7\d|TLV7\d|"
    r"ME6211|ME6206|RT9013|RT9193|AP2112|AP7361|XC62\d\d|"
    r"SPX3819|MIC52\d\d|SGM20\d\d|MCP170[023]|HT7[35]\d\d|LM2937)",
    re.IGNORECASE,
)
_INTERNAL_REG_NET_RE = re.compile(
    r"(?:^|[_-])(?:V3|VCAP|VREG|VLDO|VINT|VCORE|VDDC|VDD_?CORE|VDD_?INT|"
    r"VREF_?BP|BYP|BYPASS|NR|NFB|CBP|REGOUT|AVDD_?INT|V18_?INT)(?:$|[-_\d])",
    re.IGNORECASE,
)
_BYPASS_EXCLUDE_NET_RE = re.compile(
    r"(?:^|[_-])(?:KEY|BTN|SW|LED|DAC|ADC|AIN|PWM|GPIO|IO|PA\d|PB\d|PC\d|PD\d|PE\d|PF\d|SDA|SCL|TX|RX|MOSI|MISO|SCK|CS)(?:$|[-_\d])",
    re.IGNORECASE,
)
_DISPLAY_META_RE = re.compile(
    r"(?:SSD13\d\d|SH11\d\d|ST77\d\d|ILI9\d\d\d|GC9A\d\d|(?<![A-Za-z])(?:OLED|LCD|TFT)(?![A-Za-z])|DISPLAY|EPAPER|E-?INK)",
    re.IGNORECASE,
)
_DISPLAY_REF_RE = re.compile(r"^(?:OLED|LCD|TFT|DISP|DSP|SCREEN)(?:\d|_|$)", re.IGNORECASE)
_ROTARY_META_RE = re.compile(
    r"(?:(?:^|[^A-Za-z0-9])EC1[12][A-Za-z0-9_-]*|ENCODER|ROTARY|\bPOT(?:ENTIOMETER)?\b|RK09|WH148|TRIMMER.?PANEL)",
    re.IGNORECASE,
)
_ROTARY_EXCLUDE_META_RE = re.compile(
    r"(?:VARISTOR|\bMOV\b|TYPE.?C|\bUSB\b|MAGNETIC|AS56\d\d|TLE50\d\d|MT68\d\d)",
    re.IGNORECASE,
)
_ROTARY_REF_RE = re.compile(r"^(?:ENC|POT)(?:\d|_|$)", re.IGNORECASE)
_TACTILE_BTN_REF_RE = re.compile(r"^(?:BOOT|RESET|RST|BTN|KEY)(?:\d|_|$)", re.IGNORECASE)
_TACTILE_BTN_META_RE = re.compile(r"(?:TACT|PUSH.?BTN|SW-SMD|TS-?10\d\d|KEY_|BOOT|RESET)", re.IGNORECASE)
_RF_CONN_META_RE = re.compile(
    r"(?:(?:BW)?SMA[-_]?(?:SMD|TH|KE|JW|RP|RA|PCB|EDGE|JACK|PLUG|CONN)|"
    r"\bSMA\b|\bBNC\b|\bMMCX\b|\bMCX\b|\bSMB\b|\bTNC\b|COAX|U\.?FL|IPEX|IPX)",
    re.IGNORECASE,
)
_RF_CONN_REF_RE = re.compile(r"^(?:SMA|BNC|MMCX|MCX|TNC|RF)(?:\d|_|$)", re.IGNORECASE)
_SIDE_ENTRY_CONN_RE = re.compile(
    r"(?:TYPE.?C|USB.?C|MICRO.?USB|MINI.?USB|JST|SH1\.0|GH1\.25|PH2\.0|XH2\.54|WR-?S|R/A|RIGHT.?ANGLE|HORIZONTAL|卧贴|卧式)",
    re.IGNORECASE,
)
_VERTICAL_MICRO_COAX_RE = re.compile(r"(?:IPEX|IPX|U\.?FL|MHF\d?|K501|W\.FL)", re.IGNORECASE)
_EDGE_TAB_PKG_RE = re.compile(
    r"(?:CARD.?EDGE|PCI.?E|M\.?2|GOLD.?FINGER|FINGER|CASTELL|HALF.?HOLE|STAMP)",
    re.IGNORECASE,
)
_EDGE_TAB_REF_RE = re.compile(r"^(?:CARD|GF|FINGER)(?:\d|_|$)", re.IGNORECASE)
_SINGLE_PAD_EDGE_PKG_RE = re.compile(r"(?:PAD_RECTANGLE_SMD|GOLD|FINGER|EDGE|TAB)", re.IGNORECASE)
_ISO_XFMR_RE = re.compile(
    r"(?:XFMR|TRANSF(?:ORMER)?|\bLAN\b|MAGNETIC|HR911|H1102|HX1188|B\d{4}LS|B0505|B1205|F0505|URB\d|VRB\d|WRB\d)",
    re.IGNORECASE,
)
_ISO_OPTO_RE = re.compile(
    r"(?:EL101\d|PC817|TLP\d|ADUM\d|AMC13\d|ISO\d{3,4}|CA-IS\d|OPTO|EL357|LTV-?\d|MOC\d|HCPL|SI8\d{3}|NSI\d{4}|6N13\d|PS25\d)",
    re.IGNORECASE,
)
_ISO_EXCLUDE_RE = re.compile(r"(?:DFN2510|TVS|ESD|DIODE|FILTER-SMD_4P)", re.IGNORECASE)
_ISO_T_REF_RE = re.compile(r"^T\d+$", re.IGNORECASE)
_ISO_T_NON_XFMR_RE = re.compile(r"(?:TVS|ESD|DIODE|MOS|TRAN|SOT)", re.IGNORECASE)
_HV_BRIDGE_CAP_RE = re.compile(r"(?:[1-9]\d*\s*kV|Y[12](?:[-_ ]?CAP)?|SAFETY|X[12](?:[-_ ]?CAP)?)", re.IGNORECASE)
_LARGE_BRIDGE_PKG_RE = re.compile(r"(?:1206|1210|1808|1812|2010|2512)", re.IGNORECASE)
_RES_VALUE_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*([kKmM]|[rR]|Ω|ohm)?(?=\s|Ω|ohm|/|%|$)", re.IGNORECASE)
_RESISTOR_REF_RE = re.compile(r"^R(?:\d|_|$)", re.IGNORECASE)
_ANALOG_DOMAIN_GND_RE = re.compile(r"^(?:AGND|AVSS|GND_?A|A_?GND)$", re.IGNORECASE)
_DIGITAL_DOMAIN_GND_RE = re.compile(r"^(?:GND|DGND|DVSS|GND_?D|D_?GND|VSS)$", re.IGNORECASE)
_ANALOG_DOMAIN_PWR_RE = re.compile(
    r"^(?:A\d+(?:\.\d+)?V\d*|AVDD|AVCC|VDDA|VCCA|VAA|\d+(?:\.\d+)?V\d*_?A|VREF(?:_?\w+)?)$",
    re.IGNORECASE,
)
_DIGITAL_DOMAIN_PWR_RE = re.compile(
    r"^(?:D?\d+(?:\.\d+)?V\d*|VDD|DVDD|VCC|DVCC|VDD_?D|D_?VDD|\d+(?:\.\d+)?V\d*_?D)$",
    re.IGNORECASE,
)
_REGULATOR_REF_RE = re.compile(r"^(?:LDO|REG|VR|VREG|PMIC)(?:\d|_|$)", re.IGNORECASE)
_RECESSED_CONN_META_RE = re.compile(
    r"(?:沉板|RECESSED|MID.?MOUNT|SHIELD|METAL.?SHELL|TYPE.?C|USB|HDMI|RJ45|RJ11|SD.?CARD|SIM.?CARD|FPC)",
    re.IGNORECASE,
)
_FASTENER_METRIC_RE = re.compile(
    r"(?<![A-Za-z0-9])M(1\.2|1\.4|1\.6|2(?:\.0)?|2\.5|3(?:\.0)?|3\.5|4(?:\.0)?|5(?:\.0)?|6(?:\.0)?)(?![0-9.])",
    re.IGNORECASE,
)
_FASTENER_HEAD_MM: dict[str, float] = {
    "1.2": 2.4,
    "1.4": 2.7,
    "1.6": 3.0,
    "2": 3.8,
    "2.0": 3.8,
    "2.5": 4.7,
    "3": 5.5,
    "3.0": 5.5,
    "3.5": 6.2,
    "4": 7.0,
    "4.0": 7.0,
    "5": 8.5,
    "5.0": 8.5,
    "6": 10.0,
    "6.0": 10.0,
}
_TP_PIN_RE = re.compile(r"^(?:TP|TEST)(?:\d|_|$)", re.IGNORECASE)
_POWER_DIODE_META_RE = re.compile(
    r"(?:SCHOTTKY|SS14|SS24|SS34|SS54|B340|B540|MBR|1N58\d\d|SR[1235]\d\d|SMBJ|SMAJ|RECTIF)",
    re.IGNORECASE,
)
_LED_REF_RE = re.compile(r"^LED(?:\d|_|$)", re.IGNORECASE)
_INDUCTOR_REF_RE = re.compile(r"^L(?:\d|_|$)", re.IGNORECASE)
_INDUCTOR_EXCLUDE_RE = re.compile(
    r"^(?:FB|BLM|MMZ|NFM|CMC|FILTER)|"
    r"(?:FERRITE|BEAD|\bFB\b|\bBLM\d|\bMMZ\d|\bNFM\d|\bCMC\b|COMMON.?MODE|EMI.?FILTER)",
    re.IGNORECASE,
)
_MOSFET_REF_RE = re.compile(r"^Q(?:\d|_|$)", re.IGNORECASE)
_DIODE_REF_RE = re.compile(r"^D(?:\d|_|$)", re.IGNORECASE)
_CAP_REF_RE = re.compile(r"^(?:C|EC|CP|CT)(?:\d|_|$)", re.IGNORECASE)
_IC_REF_RE = re.compile(r"^(?:U|IC)(?:\d|_|$)", re.IGNORECASE)
_PASSIVE_REF_RE = re.compile(r"^(?:R|RN|C|EC|CP|CT|FB|LED|TP|FID|MK|J|CN|P)(?:\d|_|$)", re.IGNORECASE)
_IC_PKG_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:LGA|QFN|BGA|SOIC|TSSOP|MSOP|DFN|LQFP|WLCSP)(?:$|[^A-Za-z0-9])",
    re.IGNORECASE,
)
_RES_ARRAY_RE = re.compile(r"(?:RES[-_ ]?ARRAY|RN[-_ ]?\d|RESISTOR[-_ ]?NETWORK|R[-_ ]?NET)", re.IGNORECASE)
_FUSE_PKG_META_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:F(?:0402|0603|0805|1206|1812|2512)|FUSE(?:[-_ ]?(?:SMD|TH))?|BSMD\d*|PPTC)(?:$|[^A-Za-z0-9])",
    re.IGNORECASE,
)
_SHUNT_PKG_META_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:R(?:0402|0603|0805|1206|2010|2512)|RES[-_ ]?SMD|SHUNT)(?:$|[^A-Za-z0-9])",
    re.IGNORECASE,
)
_CHIP_IND_PKG_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:IND[-_ ]?SMD|L(?:0402|0603|0805|1206))(?:$|[^A-Za-z0-9])",
    re.IGNORECASE,
)
_COIN_BATTERY_PKG_META_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:BAT[-_ ]?SMD|CR1220|CR2032|MS621[A-Z0-9-]*)(?:$|[^A-Za-z0-9])",
    re.IGNORECASE,
)

_ANALOG_META_RE = re.compile(
    r"(?:INA\d|OPA\d|ADS\d|AMC\d|AD\d{3,4}|LM358|LM324|MCP60|TLV(?!6[12]\d|7\d\d|1117)\d{3}|OP.?AMP|"
    r"VREF|REF\d{2,4}|\bADC\b|\bDAC\b|HALL|IMU|GYRO|ACCEL|BMP\d|BME\d|SHT\d|"
    r"TMP\d|MIC|MEMS.?MIC|AUDIO|CODEC|PCM\d|WM89|ES83|TAS5|CURRENT.?SENSE|"
    r"IST83\d\d|QMC5883|HMC5883|MMC5983|MMC56\d\d|AK0991\d|RM3100|LIS3MDL|BMM150|BMM350|"
    r"ICM-?\d{4,5}|BMI\d{3}|MPU-?\d{4}|LSM\d[A-Z0-9]{2,}|KX\d{3}|ADX[LR]\d|"
    r"(?<![A-Za-z0-9])(?:GS8\d{3}|SGM8\d{3}|LTC22\d{2}|ADA4\d{3}))",
    re.IGNORECASE,
)
_ANALOG_NET_RE = re.compile(
    r"(?:^|[_-])(?:(?:HS|LP|SAR)?ADC|AIN|DAC|AOUT|VREF|AGND|AVSS|AVDD|MIC|AUDIO|SENSE|SNS|ISNS|VSNS|CSA|NTC)(?:$|[-_\d])",
    re.IGNORECASE,
)
_DIGITAL_IC_EXCLUDE_META_RE = re.compile(
    r"(?:MCU|STM32|ESP32|ESP8266|RP2040|GD32|CH32|NRF5|ATMEGA|ATTINY|PIC1|FPGA|CPLD|XC7|ICE40|EP4CE|XC6S|"
    r"FLASH|EEPROM|W25Q|GD25|24C\d|SRAM|SDRAM|DDR|PSRAM|EMMC|NAND|"
    r"CH34\d|CP210|FT232|FT2232|USB\d|TUSB|VL8|SL2\.1|FE1\.1|GL8|"
    r"ETH|PHY|LAN87|RTL8|W5500|KSZ|YT85|DP83|AX88|TJA10|SN65HVD|MAX485|SP3485|SIT10|"
    r"RTC|DS13|PCF85|RX80|BQ2\d|BQ3\d|BQ4\d|TP405|LP59|AP21|AMS11|LM11|ME62|XC62|RT90|TPS7|"
    r"SWITCH|MUX|TS3USB|TMUX|PCA95|TCA95|MCP23|74HC|74LVC|SN74|TXB0|TXS0)",
    re.IGNORECASE,
)
_TWO_PIN_RC_REF_RE = re.compile(r"^(?:R|C)(?:\d|_|$)", re.IGNORECASE)
_NC_NET_RE = re.compile(r"^(?:NC|NO_?CONNECT|UNCONNECTED|UNUSED)$", re.IGNORECASE)
_PWR_INPUT_HIGH_RE = re.compile(
    r"(?:^|[_+-])(?:VIN|VBUS|VBAT|VPWR|DCBUS|AC|HV|V_IN|PWR|12V|24V|19V|15V|9V|5V|48V|36V)(?:$|[-_\d])",
    re.IGNORECASE,
)
_ANALOG_HPWL_NET_RE = re.compile(
    r"(?:^|[_-])(?:ADC|AIN|DAC|AOUT|VREF|MIC|AUDIO|SENSE|SNS|ISNS|VSNS|NTC|TEMP|RF|ANT|LNA)(?:$|[-_\d])",
    re.IGNORECASE,
)


def _r4(val: float) -> float:
    return round(float(val), 4)


def _hex_to_rgb(hx: str) -> tuple[int, int, int]:
    s = hx.lstrip("#")
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def _hex_to_rgba(hx: str, alpha: int) -> tuple[int, int, int, int]:
    r, g, b = _hex_to_rgb(hx)
    return (r, g, b, max(0, min(255, int(alpha))))


def _board_comps(board: dict[str, Any]) -> dict[str, dict[str, Any]]:
    comps = board.get("comps")
    if isinstance(comps, dict):
        return comps
    alt = board.get("components")
    if isinstance(alt, dict):
        return alt
    return {}


def _poly_from_spec(spec: Any) -> Polygon | None:
    """Parse a polygon point ring (or dict with ``pts``/``poly``) into a valid Shapely Polygon."""
    if isinstance(spec, dict):
        pts_raw = spec.get("poly") or spec.get("pts") or spec.get("outline") or []
    else:
        pts_raw = spec or []
    if not isinstance(pts_raw, (list, tuple)) or len(pts_raw) < 3:
        return None
    ring: list[tuple[float, float]] = []
    for pt in pts_raw:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            return None
        try:
            ring.append((float(pt[0]), float(pt[1])))
        except (TypeError, ValueError):
            return None
    try:
        poly = Polygon(ring)
        if not poly.is_valid:
            poly = poly.buffer(0)
    except Exception:
        return None
    if poly.is_empty or float(poly.area) <= 1e-6:
        return None
    return poly


def _comp_meta_text(comp: dict[str, Any]) -> str:
    """Join searchable package/value/comment/mpn metadata for zone classification."""
    parts = [
        str(comp.get("pkg") or ""),
        str(comp.get("val") or ""),
        str(comp.get("comment") or ""),
        str(comp.get("mpn") or ""),
        str(comp.get("description") or ""),
    ]
    return " ".join(p for p in parts if p).strip()


def _max_pad_drill(comp: dict[str, Any]) -> float:
    best = 0.0
    for pad in comp.get("pads") or []:
        try:
            best = max(best, float(pad.get("hole", 0.0) or 0.0))
        except (TypeError, ValueError):
            continue
    return best


def _is_enclosure_shield(ref: str, comp: dict[str, Any]) -> bool:
    meta = _comp_meta_text(comp)
    return bool(_ENCLOSURE_SHIELD_REF_RE.match(ref) or _ENCLOSURE_SHIELD_PKG_RE.search(meta))


def _is_testpoint_or_fid(ref: str, comp: dict[str, Any]) -> bool:
    meta = _comp_meta_text(comp)
    return bool(_TP_FID_REF_RE.match(ref) or _TP_FID_PKG_RE.search(meta))


def _is_intentional_nested(
    ref_a: str,
    comp_a: dict[str, Any],
    poly_a: Any,
    ref_b: str,
    comp_b: dict[str, Any],
    poly_b: Any,
    inter_area: float,
) -> bool:
    """Return True for intentional nested shield-can, heatsink, or testpoint overlaps."""
    area_a = float(poly_a.area)
    area_b = float(poly_b.area)
    min_area = min(area_a, area_b)
    if min_area <= 1e-6:
        return True
    sh_a = _is_enclosure_shield(ref_a, comp_a)
    sh_b = _is_enclosure_shield(ref_b, comp_b)
    tp_a = _is_testpoint_or_fid(ref_a, comp_a)
    tp_b = _is_testpoint_or_fid(ref_b, comp_b)
    if sh_a or sh_b:
        if sh_a and not sh_b and area_a >= area_b and (inter_area / area_b) >= 0.50:
            return True
        if sh_b and not sh_a and area_b >= area_a and (inter_area / area_a) >= 0.50:
            return True
        if sh_a and sh_b:
            return False
    if (tp_a or tp_b) and (inter_area / min_area) >= 0.80:
        return True
    return False


def _is_small_signal_u_fet(comp: dict[str, Any], net_set: set[str]) -> bool:
    """Return True for 3-pin SOT-23/SC-70 U*-named small-signal MOSFETs without SMPS cues."""
    pads = comp.get("pads") or []
    if len(pads) > 3:
        return False
    pkg = str(comp.get("pkg") or "")
    if not _SMALL_SIGNAL_FET_PKG_RE.search(pkg):
        return False
    meta = _comp_meta_text(comp)
    if _SMPS_META_RE.search(meta):
        return False
    if any(_POWER_SW_NET_RE.search(n) and not _CTRL_SUFFIX_RE.search(n) for n in net_set):
        return False
    if any(_POWER_RAIL_INPUT_NET_RE.search(n) and not _CTRL_SUFFIX_RE.search(n) for n in net_set):
        return False
    return True


def _collect_switching_topology_ex(
    comps_raw: dict[str, dict[str, Any]],
) -> tuple[set[str], set[str], dict[str, set[str]], dict[str, list[str]]]:
    """Identify switching-node nets, regulator ICs, inductor-side rails, and async Boost rectifiers.

    Combines regulator metadata matching with pure 2-pin inductor topology inference
    so anonymous switching nodes and asynchronous diode-rectified Boost stages are
    captured without hardcoding specific IC part numbers.
    """
    sw_nets: set[str] = set()
    net_to_comps: dict[str, list[str]] = collections.defaultdict(list)
    for sref, comp in comps_raw.items():
        if not sref or str(sref).startswith("_") or is_component_dnp(comp):
            continue
        ref_s = str(sref)
        pads = comp.get("pads") or []
        nets = {str(p.get("net") or "").strip() for p in pads if str(p.get("net") or "").strip()}
        for net in nets:
            net_to_comps[net].append(ref_s)
        if not _IC_REF_RE.match(ref_s):
            continue
        meta = _comp_meta_text(comp)
        if _LDO_META_RE.search(meta) or (_ANALOG_META_RE.search(meta) and not _POWER_IC_META_RE.search(meta)):
            continue
        if _is_small_signal_u_fet(comp, nets):
            continue
        if not _POWER_IC_META_RE.search(meta):
            continue
        for net in nets:
            if _NC_NET_RE.match(net) or is_gnd_plane_net(net) or is_power_or_gnd_net(net):
                continue
            if _CTRL_SUFFIX_RE.search(net):
                continue
            sw_nets.add(net)

    topo_sw_ics: set[str] = set()
    ic_ind_pwr_nets: dict[str, set[str]] = collections.defaultdict(set)
    async_boost_rectifiers: dict[str, set[str]] = collections.defaultdict(set)
    for sref in sorted(comps_raw.keys()):
        comp = comps_raw[sref]
        ref_s = str(sref or "").strip()
        if not ref_s or ref_s.startswith("_") or is_component_dnp(comp):
            continue
        if not _INDUCTOR_REF_RE.match(ref_s) or _LED_REF_RE.match(ref_s):
            continue
        meta = _comp_meta_text(comp)
        if _INDUCTOR_EXCLUDE_RE.search(ref_s) or _INDUCTOR_EXCLUDE_RE.search(meta):
            continue
        pads = comp.get("pads") or []
        if len(pads) != 2:
            continue
        pad_nets = [str(p.get("net") or "").strip() for p in pads]
        if not all(pad_nets) or len(set(pad_nets)) != 2:
            continue
        n0, n1 = pad_nets
        if _NC_NET_RE.match(n0) or _NC_NET_RE.match(n1):
            continue
        if is_gnd_plane_net(n0) or is_gnd_plane_net(n1):
            continue
        p0 = is_power_or_gnd_net(n0)
        p1 = is_power_or_gnd_net(n1)
        # Exclude dual-power DC filter inductors (p0 & p1) and signal/RF inductors (not p0 & not p1)
        if p0 == p1:
            continue
        pwr_net, sw_net = (n0, n1) if p0 else (n1, n0)
        if _CTRL_SUFFIX_RE.search(sw_net):
            continue
        for oref in net_to_comps.get(sw_net, []):
            if oref == ref_s or not (_IC_REF_RE.match(oref) or _REGULATOR_REF_RE.match(oref)):
                continue
            oc = comps_raw.get(oref)
            if not isinstance(oc, dict):
                continue
            opkg = str(oc.get("pkg") or "")
            if _CONNECTOR_REF_RE.match(oref) or _CONNECTOR_PKG_RE.search(opkg):
                continue
            ometa = _comp_meta_text(oc)
            opads = oc.get("pads") or []
            sw_pin_count = sum(1 for p in opads if str(p.get("net") or "").strip() == sw_net)
            if _LDO_META_RE.search(ometa) or (
                _ANALOG_META_RE.search(ometa) and not _POWER_IC_META_RE.search(ometa) and sw_pin_count < 2
            ):
                continue
            if not (3 <= len(opads) <= 28):
                continue
            onets = {str(p.get("net") or "").strip() for p in opads if str(p.get("net") or "").strip()}
            has_gnd = any(is_gnd_plane_net(n) for n in onets)
            if not has_gnd:
                continue
            has_other_pwr = any(
                is_power_or_gnd_net(n) and not is_gnd_plane_net(n) and n != pwr_net
                for n in onets
            )
            if has_other_pwr:
                sw_nets.add(sw_net)
                topo_sw_ics.add(oref)
                ic_ind_pwr_nets[oref].add(pwr_net)
                continue
            # Asynchronous diode-rectified Boost: SW node connects to a non-LED diode (2-3 pins)
            # feeding a distinct output power rail while the IC itself only sees pwr_net and GND.
            found_boost_diode = False
            for dref in net_to_comps.get(sw_net, []):
                if dref in (ref_s, oref) or not _DIODE_REF_RE.match(dref) or _LED_REF_RE.match(dref):
                    continue
                dc = comps_raw.get(dref)
                if not isinstance(dc, dict) or is_component_dnp(dc):
                    continue
                dpads = dc.get("pads") or []
                if not (2 <= len(dpads) <= 3):
                    continue
                dmeta = f"{dc.get('pkg') or ''} {dc.get('comment') or ''} {dc.get('mpn') or ''}".upper()
                if "LED" in dmeta:
                    continue
                dnets = {str(p.get("net") or "").strip() for p in dpads if str(p.get("net") or "").strip()}
                out_rails = sorted(
                    dn for dn in dnets
                    if is_power_or_gnd_net(dn) and not is_gnd_plane_net(dn) and dn != pwr_net
                )
                if out_rails:
                    found_boost_diode = True
                    for out_rail in out_rails:
                        async_boost_rectifiers[out_rail].add(dref)
            if found_boost_diode:
                sw_nets.add(sw_net)
                topo_sw_ics.add(oref)
                ic_ind_pwr_nets[oref].add(pwr_net)
    return (
        sw_nets,
        topo_sw_ics,
        dict(ic_ind_pwr_nets),
        {rail: sorted(drefs) for rail, drefs in async_boost_rectifiers.items()},
    )


def _collect_switching_topology(
    comps_raw: dict[str, dict[str, Any]],
) -> tuple[set[str], set[str], dict[str, set[str]]]:
    """Identify switching-node nets, regulator ICs, and inductor-side output rails."""
    sw_nets, topo_sw_ics, ic_ind_pwr_nets, _rectifiers = _collect_switching_topology_ex(comps_raw)
    return sw_nets, topo_sw_ics, ic_ind_pwr_nets


def _collect_switching_nets(comps_raw: dict[str, dict[str, Any]]) -> set[str]:
    """Identify nets directly driven by switching regulator ICs (including anonymous nets)."""
    sw_nets, _topo_ics, _ic_ind_pwr = _collect_switching_topology(comps_raw)
    return sw_nets


def _collect_one_hop_analog_refs(
    comps_raw: dict[str, dict[str, Any]],
    switching_nets: set[str] | None = None,
) -> set[str]:
    """Infer small analog front-end ICs (<20 pads) bridged via 1-hop 2-pin R/C passives to analog nets.

    Excludes digital MCUs, FPGAs, memories, clock/RF parts, connectors, transceivers,
    and switching/LDO power devices so anonymous intermediate op-amp/ADC-driver nodes
    are classified as ``ANALOG_SENS`` without perturbing digital or power ICs.
    """
    net_to_passives: dict[str, list[str]] = collections.defaultdict(list)
    for ref, comp in comps_raw.items():
        if not isinstance(comp, dict) or is_component_dnp(comp):
            continue
        sref = str(ref or "").strip()
        if not sref or sref.startswith("_") or not _TWO_PIN_RC_REF_RE.match(sref):
            continue
        pads = comp.get("pads") or []
        if len(pads) != 2:
            continue
        if _RES_ARRAY_RE.search(_comp_meta_text(comp)):
            continue
        n0 = str(pads[0].get("net") or "").strip()
        n1 = str(pads[1].get("net") or "").strip()
        if not n0 or not n1 or n0 == n1:
            continue
        net_to_passives[n0].append(n1)
        net_to_passives[n1].append(n0)

    sw_set = switching_nets or set()
    matched: set[str] = set()
    for ref, comp in comps_raw.items():
        if not isinstance(comp, dict) or is_component_dnp(comp):
            continue
        sref = str(ref or "").strip()
        if not sref or sref.startswith("_") or not _IC_REF_RE.match(sref):
            continue
        pads = comp.get("pads") or []
        n_pads = len(pads)
        if not (3 <= n_pads < 20):
            continue
        pkg = str(comp.get("pkg") or "")
        if _CONNECTOR_REF_RE.match(sref) or _CONNECTOR_PKG_RE.search(pkg):
            continue
        if _CLOCK_REF_RE.match(sref) or _RF_REF_RE.match(sref):
            continue
        meta = _comp_meta_text(comp)
        if (
            _LDO_META_RE.search(meta)
            or _POWER_IC_META_RE.search(meta)
            or _SMPS_META_RE.search(meta)
            or _CLOCK_META_RE.search(meta)
            or _RF_META_RE.search(meta)
            or _DIGITAL_IC_EXCLUDE_META_RE.search(meta)
        ):
            continue
        nets = {str(p.get("net") or "").strip() for p in pads if str(p.get("net") or "").strip()}
        if any((n in sw_set) or (_POWER_SW_NET_RE.search(n) and not _CTRL_SUFFIX_RE.search(n)) for n in nets):
            continue
        found = False
        for n in nets:
            if _NC_NET_RE.match(n) or is_gnd_plane_net(n) or is_power_or_gnd_net(n) or _CTRL_SUFFIX_RE.search(n):
                continue
            for other_n in net_to_passives.get(n, ()):
                if _NC_NET_RE.match(other_n) or is_gnd_plane_net(other_n) or is_power_or_gnd_net(other_n):
                    continue
                if _CTRL_SUFFIX_RE.search(other_n):
                    continue
                if _ANALOG_NET_RE.search(other_n):
                    found = True
                    break
            if found:
                break
        if found:
            matched.add(sref)
    return matched


def _is_smd_diode_pkg(pkg: str, n_pads: int) -> bool:
    """Return True for 2-pad SMD diode/TVS packages (SMA/SMAF/SMB/SMC/DO-214/SOD)."""
    return n_pads <= 2 and not _RF_COAX_PKG_RE.search(pkg) and bool(_DIODE_PKG_RE.search(pkg))


def classify_component_zone(
    ref: str,
    comp: dict[str, Any],
    net_roles: dict[str, str] | None = None,
    switching_nets: set[str] | None = None,
    one_hop_analog_refs: set[str] | None = None,
) -> str:
    """Classify a component into one of the canonical functional placement zones.

    Zones: ``CONNECTOR``, ``MOUNTING``, ``CLOCK``, ``RF``, ``POWER_SW``,
    ``ANALOG_SENS``, ``HMI_DISPLAY``, ``DECAP``, ``MCU_DIG``, ``PASSIVE``.
    """
    sref = str(ref or "").strip()
    pads = comp.get("pads") or []
    n_pads = len(pads)
    nets = [str(p.get("net") or "").strip() for p in pads if str(p.get("net") or "").strip()]
    net_set = set(nets)
    pkg = str(comp.get("pkg") or "")
    meta = _comp_meta_text(comp)
    max_drill = _max_pad_drill(comp)
    roles = net_roles or {}

    def _has_role(target: str) -> bool:
        return any(str(roles.get(n, "")).lower() == target for n in net_set)

    # 1. MOUNTING (check before generic prefixes so MH1/H1/M3 with large holes classify cleanly)
    if _MOUNTING_REF_RE.match(sref) and (max_drill >= 2.0 or n_pads <= 2):
        return "MOUNTING"
    if _H_MOUNTING_REF_RE.match(sref) and (max_drill >= 2.0 or n_pads <= 1):
        return "MOUNTING"
    if _MOUNTING_PKG_RE.search(pkg) and (max_drill >= 2.0 or n_pads <= 1):
        return "MOUNTING"
    if n_pads <= 1 and max_drill >= 2.0 and not _CONNECTOR_REF_RE.match(sref):
        return "MOUNTING"

    # 1b. HMI_DISPLAY (OLED/LCD/TFT display modules & FPC headers, kept out of MCU_DIG)
    if (
        n_pads >= 3
        and not _CAP_REF_RE.match(sref)
        and not re.match(r"^(?:R|RN|L|D|FB|LED)(?:\d|_|$)", sref, re.IGNORECASE)
        and (_DISPLAY_META_RE.search(meta) or _DISPLAY_REF_RE.match(sref))
        and not (_CONNECTOR_REF_RE.match(sref) and n_pads <= 6)
    ):
        return "HMI_DISPLAY"

    # 2. CONNECTOR (including edge-mounted connectors, switches, battery holders, RF coax)
    # Guard 2-pad SMD diode packages (SMA/SMAF/SMB/DO-214/SOD) against RF SMA collision,
    # and treat U*-named coin/backup battery cells (without HOLD) as PASSIVE below.
    is_smd_diode = _is_smd_diode_pkg(pkg, n_pads)
    is_bare_sma_conn = (
        not is_smd_diode
        and bool(_BARE_SMA_RE.search(pkg))
        and (
            n_pads >= 3
            or bool(_RF_CONN_REF_RE.match(sref))
            or (bool(_CONNECTOR_REF_RE.match(sref)) and not _DIODE_REF_RE.match(sref))
        )
    )
    is_coin_battery = (
        n_pads <= 2
        and (
            bool(_COIN_BATTERY_PKG_META_RE.search(pkg))
            or bool(_COIN_BATTERY_PKG_META_RE.search(meta))
            or (
                bool(_IC_REF_RE.match(sref))
                and "BATTERY" in meta.upper()
                and "HOLD" not in meta.upper()
            )
        )
    )
    if is_coin_battery and not _CONNECTOR_REF_RE.match(sref):
        return "PASSIVE"
    if not is_smd_diode and (_CONNECTOR_REF_RE.match(sref) or _CONNECTOR_PKG_RE.search(pkg) or is_bare_sma_conn):
        return "CONNECTOR"
    # Note: pure PCB antennas named ANT* are classified under RF below unless tagged connector above

    # 2b. Package/metadata-first non-IC U* passives (fuses, Kelvin shunts, 2-pad chip inductors)
    if _IC_REF_RE.match(sref):
        if n_pads == 2 and (_FUSE_PKG_META_RE.search(pkg) or _FUSE_PKG_META_RE.search(meta)):
            return "PASSIVE"
        if (
            n_pads in (2, 4)
            and not _IC_PKG_RE.search(pkg)
            and (_SHUNT_PKG_META_RE.search(pkg) or _SHUNT_PKG_META_RE.search(meta))
        ):
            return "PASSIVE"
        if n_pads == 2 and _CHIP_IND_PKG_RE.search(pkg):
            has_sw_ind = _has_role("power_sw") or any(
                _POWER_SW_NET_RE.search(n) and not _CTRL_SUFFIX_RE.search(n) for n in net_set
            )
            if not has_sw_ind and switching_nets:
                has_sw_ind = any(n in switching_nets for n in net_set)
            return "POWER_SW" if has_sw_ind else "PASSIVE"

    # 3. CLOCK
    if _CLOCK_REF_RE.match(sref) or _CLOCK_META_RE.search(meta):
        return "CLOCK"
    if (
        (2 <= n_pads <= 6)
        and not _PASSIVE_REF_RE.match(sref)
        and not _INDUCTOR_REF_RE.match(sref)
        and not _DIODE_REF_RE.match(sref)
        and not _MOSFET_REF_RE.match(sref)
        and (_has_role("clock") or any(_CLOCK_NET_RE.search(n) for n in net_set))
    ):
        return "CLOCK"

    # 4. RF
    if _RF_REF_RE.match(sref) or _RF_META_RE.search(meta):
        return "RF"
    rf_sig_nets = [
        n
        for n in net_set
        if not is_power_or_gnd_net(n)
        and not _CTRL_SUFFIX_RE.search(n)
        and (roles.get(n, "").lower() == "rf" or _RF_NET_RE.search(n))
    ]
    if rf_sig_nets and (
        _IC_REF_RE.match(sref)
        or (n_pads <= 6 and not _CAP_REF_RE.match(sref) and not re.match(r"^R\d", sref, re.IGNORECASE))
    ):
        if not (_IC_REF_RE.match(sref) and n_pads >= 40 and not _RF_META_RE.search(meta)):
            return "RF"

    # 5. POWER_SW (switching inductors, MOSFETs, buck/boost/PMIC ICs, power diodes)
    has_sw_net = _has_role("power_sw") or any(
        _POWER_SW_NET_RE.search(n) and not _CTRL_SUFFIX_RE.search(n) for n in net_set
    )
    if not has_sw_net and switching_nets:
        has_sw_net = any(n in switching_nets for n in net_set)
    has_pwr_in_net = any(
        _POWER_RAIL_INPUT_NET_RE.search(n) and not _CTRL_SUFFIX_RE.search(n) for n in net_set
    )
    # Only inductors on genuine switching nodes (or wired to a switching regulator's switch net)
    # are noisy POWER_SW sources; ferrite beads and DC/analog filter inductors stay PASSIVE.
    if _INDUCTOR_REF_RE.match(sref) and not _LED_REF_RE.match(sref):
        if _INDUCTOR_EXCLUDE_RE.search(sref) or _INDUCTOR_EXCLUDE_RE.search(meta):
            return "PASSIVE"
        if has_sw_net:
            return "POWER_SW"
        return "PASSIVE"
    if _MOSFET_REF_RE.match(sref):
        # Tiny small-signal/CC-switch MOSFETs (SOT-23/SOT-363/SOT-563/SC-70) without
        # switching-node or power-input nets should NOT be misclassified as noisy SMPS switchers.
        is_small_pkg = bool(_SMALL_SIGNAL_FET_PKG_RE.search(pkg))
        if has_sw_net or has_pwr_in_net:
            return "POWER_SW"
        if not is_small_pkg and (_POWER_FET_META_RE.search(meta) or not pkg):
            return "POWER_SW"
        if not is_small_pkg and n_pads >= 4 and not any(
            tok in pkg.upper() for tok in ("SOT", "SC70", "SC-70", "DFN1", "DFN2")
        ):
            return "POWER_SW"
        return "PASSIVE"
    if _IC_REF_RE.match(sref):
        # Mirror Q* small-signal SOT-23/SC-70 MOSFET protection for U*-numbered 3-pin load switches
        # without switching nodes, power-input rails, or explicit SMPS keywords.
        is_small_signal_u_fet = (
            not has_sw_net
            and not has_pwr_in_net
            and _is_small_signal_u_fet(comp, net_set)
        )
        if not is_small_signal_u_fet and _POWER_IC_META_RE.search(meta):
            return "POWER_SW"
        if has_sw_net and n_pads < 32:
            return "POWER_SW"
        if (
            has_pwr_in_net
            and n_pads <= 16
            and not _ANALOG_META_RE.search(meta)
            and not _LDO_META_RE.search(meta)
            and not (one_hop_analog_refs and sref in one_hop_analog_refs)
        ):
            return "POWER_SW"
    if _DIODE_REF_RE.match(sref) and not _LED_REF_RE.match(sref):
        if _POWER_DIODE_META_RE.search(meta) or has_sw_net:
            return "POWER_SW"
        if n_pads == 2 and any(_POWER_RAIL_INPUT_NET_RE.search(n) for n in net_set):
            return "POWER_SW"

    # 6. ANALOG_SENS
    is_r_named_sensor_ic = (
        bool(re.match(r"^R(?:\d|_|$)", sref, re.IGNORECASE))
        and not bool(re.match(r"^RN(?:\d|_|$)", sref, re.IGNORECASE))
        and n_pads >= 6
        and bool(_IC_PKG_RE.search(pkg))
        and not bool(_RES_ARRAY_RE.search(meta))
        and bool(_ANALOG_META_RE.search(meta))
    )
    if _IC_REF_RE.match(sref):
        if _ANALOG_META_RE.search(meta):
            return "ANALOG_SENS"
        has_analog_net = _has_role("analog") or any(
            _ANALOG_NET_RE.search(n) and not _CTRL_SUFFIX_RE.search(n) for n in net_set
        )
        if has_analog_net and n_pads < 32 and not _LDO_META_RE.search(meta):
            return "ANALOG_SENS"
        if one_hop_analog_refs and sref in one_hop_analog_refs and n_pads < 20 and not _LDO_META_RE.search(meta):
            return "ANALOG_SENS"
    elif re.match(r"^(?:MIC|SEN|SNS|OPA|INA|ADS|AMC)(?:\d|_|$)", sref, re.IGNORECASE):
        return "ANALOG_SENS"
    elif is_r_named_sensor_ic:
        return "ANALOG_SENS"
    elif _ANALOG_META_RE.search(meta) and not _CAP_REF_RE.match(sref) and not re.match(r"^R\d", sref, re.IGNORECASE):
        return "ANALOG_SENS"

    # 7. DECAP (2-pin C* bridging one GND net and one non-GND power rail)
    if _CAP_REF_RE.match(sref) and n_pads == 2:
        gnd_nets = [n for n in net_set if roles.get(n, "").lower() == "gnd" or is_gnd_plane_net(n)]
        pwr_nets = [
            n
            for n in net_set
            if n not in gnd_nets
            and (roles.get(n, "").lower() == "power" or (is_power_or_gnd_net(n) and not is_gnd_plane_net(n)))
        ]
        if len(net_set) == 2 and gnd_nets and pwr_nets:
            return "DECAP"

    # 8. MCU_DIG (multi-pin U* ICs >= 8 pins not already classified)
    if _IC_REF_RE.match(sref) and n_pads >= 8:
        return "MCU_DIG"

    # 9. PASSIVE (remaining R/C/FB/D/LED/TP and small auxiliary parts)
    return "PASSIVE"


def _compute_comp_body_poly(
    comp: dict[str, Any],
    ov: dict[str, Any] | None,
    comp_pads: list[dict[str, Any]],
) -> tuple[Polygon, tuple[float, float], str]:
    """Compute effective 2D courtyard/body Polygon in board coordinates.

    Priority: transformed ``aoutline`` -> transformed local ``outline`` ->
    union/convex-hull/bbox of effective pads -> minimal fallback box around ``(cx, cy)``.
    """
    cx, cy, _rot, mir, _vrot = resolve_comp_pose(comp, ov)
    side = "BOT" if mir else "TOP"

    aout = comp.get("aoutline")
    if isinstance(aout, (list, tuple)) and len(aout) >= 3:
        try:
            pts = _transform_pad_poly(list(aout), comp, ov) if ov is not None else [(float(p[0]), float(p[1])) for p in aout]
            poly = Polygon(pts)
            if not poly.is_valid:
                poly = poly.buffer(0)
            if not poly.is_empty and float(poly.area) > 1e-6:
                return poly, (cx, cy), side
        except (TypeError, ValueError, IndexError):
            pass

    loc_out = comp.get("outline")
    if isinstance(loc_out, (list, tuple)) and len(loc_out) >= 3:
        try:
            raw_loc = [(float(p[0]), float(p[1])) for p in loc_out]
            pts = transform_local_points(comp, raw_loc, placement=ov)
            poly = Polygon(pts)
            if not poly.is_valid:
                poly = poly.buffer(0)
            if not poly.is_empty and float(poly.area) > 1e-6:
                return poly, (cx, cy), side
        except (TypeError, ValueError, IndexError):
            pass

    pad_geoms = [p["g"] for p in comp_pads if p.get("g") is not None and not p["g"].is_empty]
    if pad_geoms:
        try:
            merged = unary_union(pad_geoms)
            hull = merged.convex_hull
            if isinstance(hull, Polygon) and not hull.is_empty and float(hull.area) > 1e-6:
                return hull, (cx, cy), side
            minx, miny, maxx, maxy = merged.bounds
            if maxx - minx < 0.2:
                cx_m = 0.5 * (minx + maxx)
                minx, maxx = cx_m - 0.1, cx_m + 0.1
            if maxy - miny < 0.2:
                cy_m = 0.5 * (miny + maxy)
                miny, maxy = cy_m - 0.1, cy_m + 0.1
            return box(minx, miny, maxx, maxy), (cx, cy), side
        except Exception:
            pass

    return box(cx - 0.5, cy - 0.5, cx + 0.5, cy + 0.5), (cx, cy), side


def _iter_geom_coords(geom: Any) -> list[tuple[float, float]]:
    """Collect exterior/interior vertex coordinates from any Shapely geometry."""
    coords: list[tuple[float, float]] = []
    if geom is None or geom.is_empty:
        return coords
    gt = geom.geom_type
    if gt == "Point":
        coords.append((float(geom.x), float(geom.y)))
    elif gt in ("LineString", "LinearRing"):
        coords.extend((float(x), float(y)) for x, y in geom.coords)
    elif gt == "Polygon":
        coords.extend((float(x), float(y)) for x, y in geom.exterior.coords)
        for ring in geom.interiors:
            coords.extend((float(x), float(y)) for x, y in ring.coords)
    elif hasattr(geom, "geoms"):
        for sub in geom.geoms:
            coords.extend(_iter_geom_coords(sub))
    return coords


def _parse_fastener_head_spec(
    ref: str,
    comp: dict[str, Any] | None,
    default_head_mm: float,
    drill_mm: float,
) -> tuple[float, str, str | None]:
    """Resolve realistic fastener head diameter (mm) from explicit metadata or metric size."""
    if isinstance(comp, dict):
        for key in ("head_dia_mm", "fastener_head_dia_mm"):
            raw = comp.get(key)
            if raw is not None:
                try:
                    val = float(raw)
                    if math.isfinite(val) and val > 0.1:
                        return max(val, float(drill_mm) + 0.3), "explicit", None
                except (TypeError, ValueError):
                    pass
        meta = f"{_comp_meta_text(comp)} {ref}".strip()
    else:
        meta = str(ref or "").strip()

    m = _FASTENER_METRIC_RE.search(meta)
    if m:
        spec_key = m.group(1)
        head_mm = _FASTENER_HEAD_MM.get(spec_key)
        if head_mm is not None:
            norm_spec = f"M{spec_key[:-2] if spec_key.endswith('.0') else spec_key}"
            return max(head_mm, float(drill_mm) + 0.5), "parsed_metric", norm_spec

    return max(float(default_head_mm), float(drill_mm) + 2.0), "default", None


def _collect_mounting_holes(
    board: dict[str, Any],
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    hole_head_diameter_mm: float,
) -> list[dict[str, Any]]:
    """Extract and deduplicate mounting/NPTH screw-head keepout zones with realistic fastener heads."""
    raw_holes: list[dict[str, Any]] = []

    def _add_round(
        href: str,
        hx: float,
        hy: float,
        drill_mm: float,
        source: str,
        *,
        comp: dict[str, Any] | None = None,
        side: str = "BOTH",
        is_th_keepout: bool = True,
    ) -> None:
        ko_d, head_source, fastener_spec = _parse_fastener_head_spec(
            href, comp, hole_head_diameter_mm, drill_mm
        )
        ko_r = ko_d / 2.0
        poly = Point(hx, hy).buffer(ko_r, quad_segs=24)
        raw_holes.append(
            {
                "ref": href,
                "x": hx,
                "y": hy,
                "drill_mm": drill_mm,
                "keepout_d": ko_d,
                "keepout_r": ko_r,
                "head_source": head_source,
                "fastener_spec": fastener_spec,
                "side": side,
                "is_th_keepout": is_th_keepout,
                "poly": poly,
                "source": source,
            }
        )

    # 1. Explicit board["npth_holes"]
    for idx, nh in enumerate(board.get("npth_holes") or []):
        if not isinstance(nh, dict):
            continue
        try:
            hx = float(nh["x"])
            hy = float(nh["y"])
        except (KeyError, TypeError, ValueError):
            continue
        href = str(nh.get("ref") or f"NPTH{idx + 1}")
        comp_obj = comps_info[href]["comp"] if href in comps_info else None
        if (
            str(nh.get("hole_shape") or "").lower() == "slot"
            and nh.get("slot_length") is not None
            and nh.get("slot_width") is not None
        ):
            try:
                slen = float(nh["slot_length"])
                swid = float(nh["slot_width"])
                srot = math.radians(float(nh.get("slot_rot") or 0.0))
                if swid > 1e-6 and slen > 1e-6:
                    is_mh_ref = (
                        href in comps_info and comps_info[href]["zone"] == "MOUNTING"
                    ) or bool(_MOUNTING_REF_RE.match(href))
                    if swid < 2.0 and not is_mh_ref:
                        continue
                    ko_d, head_source, fastener_spec = _parse_fastener_head_spec(
                        href, comp_obj, hole_head_diameter_mm, swid
                    )
                    half_seg = max(0.0, (slen - swid) / 2.0)
                    if half_seg > 1e-6:
                        dx, dy = half_seg * math.cos(srot), half_seg * math.sin(srot)
                        poly = LineString([(hx - dx, hy - dy), (hx + dx, hy + dy)]).buffer(
                            ko_d / 2.0, quad_segs=24
                        )
                    else:
                        poly = Point(hx, hy).buffer(ko_d / 2.0, quad_segs=24)
                    raw_holes.append(
                        {
                            "ref": href,
                            "x": hx,
                            "y": hy,
                            "drill_mm": swid,
                            "keepout_d": ko_d,
                            "keepout_r": ko_d / 2.0,
                            "head_source": head_source,
                            "fastener_spec": fastener_spec,
                            "side": "BOTH",
                            "is_th_keepout": True,
                            "poly": poly,
                            "source": "npth_slot",
                        }
                    )
                    continue
            except (TypeError, ValueError):
                pass
        try:
            dia = float(nh["dia"]) if nh.get("dia") is not None else float(nh.get("r", 0.0)) * 2.0
        except (TypeError, ValueError):
            continue
        is_mh_ref = (
            href in comps_info and comps_info[href]["zone"] == "MOUNTING"
        ) or bool(_MOUNTING_REF_RE.match(href))
        if dia >= 2.0 or (dia > 1e-6 and is_mh_ref):
            _add_round(href, hx, hy, dia, "npth_hole", comp=comp_obj, side="BOTH", is_th_keepout=True)

    # 2. MOUNTING-classified components
    for ref in sorted(comps_info.keys()):
        info = comps_info[ref]
        if info["zone"] != "MOUNTING":
            continue
        cpads = pads_by_ref.get(ref, [])
        big_pads = [p for p in cpads if float(p.get("hole", 0.0) or 0.0) >= 2.0]
        if big_pads:
            for p in big_pads:
                _add_round(
                    ref,
                    float(p["c"][0]),
                    float(p["c"][1]),
                    float(p["hole"]),
                    "mounting_comp",
                    comp=info["comp"],
                    side="BOTH",
                    is_th_keepout=True,
                )
        else:
            actual_drill = _max_pad_drill(info["comp"])
            if actual_drill > 1e-6:
                drill_est = actual_drill
            else:
                _, hsrc, _ = _parse_fastener_head_spec(ref, info["comp"], hole_head_diameter_mm, 0.0)
                drill_est = 1.2 if hsrc != "default" else max(float(hole_head_diameter_mm) - 2.0, 2.5)
            # Single-side SMD nut/standoff (drill < 2.0 mm): preserve component side
            _add_round(
                ref,
                float(info["cx"]),
                float(info["cy"]),
                drill_est,
                "mounting_comp",
                comp=info["comp"],
                side=info["side"],
                is_th_keepout=(actual_drill >= 2.0),
            )

    # 3. Large TH/NPTH pads (>= 2.0 mm drill) on synthetic _FREE* or mounting-named components
    for ref in sorted(pads_by_ref.keys()):
        cpads = pads_by_ref[ref]
        is_free_or_mh = ref.startswith("_") or bool(_MOUNTING_REF_RE.match(ref)) or bool(_H_MOUNTING_REF_RE.match(ref))
        if not is_free_or_mh:
            continue
        comp_obj = comps_info[ref]["comp"] if ref in comps_info else None
        for p in cpads:
            drill = float(p.get("hole", 0.0) or 0.0)
            if drill >= 2.0 and (p.get("th") or p.get("plated") is False):
                _add_round(
                    ref,
                    float(p["c"][0]),
                    float(p["c"][1]),
                    drill,
                    "large_th_pad",
                    comp=comp_obj,
                    side="BOTH",
                    is_th_keepout=True,
                )

    # Deduplicate holes within 0.15 mm center tolerance on compatible sides,
    # preferring explicit/parsed specs and TH keepouts.
    spec_rank = {"explicit": 2, "parsed_metric": 1, "default": 0}
    deduped: list[dict[str, Any]] = []
    for h in sorted(
        raw_holes,
        key=lambda r: (
            -spec_rank.get(r["head_source"], 0),
            -int(bool(r["is_th_keepout"])),
            -r["keepout_r"],
            r["ref"],
        ),
    ):
        matched = False
        for ex in deduped:
            same_or_both = (
                ex["side"] == h["side"] or ex["side"] == "BOTH" or h["side"] == "BOTH"
            )
            if same_or_both and math.hypot(h["x"] - ex["x"], h["y"] - ex["y"]) <= 0.15:
                if h["is_th_keepout"] and not ex["is_th_keepout"]:
                    ex["is_th_keepout"] = True
                    ex["side"] = "BOTH"
                matched = True
                break
        if not matched:
            deduped.append(h)
    deduped.sort(key=lambda r: (r["ref"], round(r["x"], 4), round(r["y"], 4), r["side"]))
    return deduped


def _classify_net_bucket(net: str, diff_nets: set[str]) -> str:
    if is_gnd_plane_net(net):
        return "gnd"
    if net in diff_nets:
        return "diff_pair"
    if _CLOCK_NET_RE.search(net) and not _CTRL_SUFFIX_RE.search(net):
        return "clock"
    if _ANALOG_HPWL_NET_RE.search(net) and not _CTRL_SUFFIX_RE.search(net) and not is_power_or_gnd_net(net):
        return "analog"
    if is_power_or_gnd_net(net) or (_POWER_SW_NET_RE.search(net) and not _CTRL_SUFFIX_RE.search(net)):
        return "power"
    return "signal"


def _prim_mst_edges(points: list[tuple[float, float]], *, max_pts: int = 250) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Compute deterministic Euclidean Prim MST edges over ``points`` (uniformly subsampled if > ``max_pts``)."""
    n = len(points)
    if n < 2:
        return []
    # Canonical lexicographic sort ensures 100% deterministic MST regardless of dict/pad order
    sorted_pts = sorted(points, key=lambda p: (round(float(p[0]), 4), round(float(p[1]), 4)))
    if n > max_pts:
        step = (n - 1) / float(max_pts - 1)
        pts = [sorted_pts[int(round(i * step))] for i in range(max_pts)]
        n = len(pts)
    else:
        pts = sorted_pts
    if n == 2:
        return [(pts[0], pts[1])]

    in_tree = [False] * n
    best_dist = [float("inf")] * n
    parent = [-1] * n
    in_tree[0] = True
    edges: list[tuple[tuple[float, float], tuple[float, float]]] = []
    px, py = pts[0]
    for j in range(1, n):
        dx = pts[j][0] - px
        dy = pts[j][1] - py
        best_dist[j] = round(dx * dx + dy * dy, 8)
        parent[j] = 0

    for _ in range(n - 1):
        u = -1
        best_key: tuple[float, int, int] = (float("inf"), 10**9, 10**9)
        for j in range(n):
            if not in_tree[j]:
                cand_key = (best_dist[j], parent[j], j)
                if cand_key < best_key:
                    best_key = cand_key
                    u = j
        if u == -1:
            break
        in_tree[u] = True
        p = parent[u]
        if p >= 0:
            a, b = pts[p], pts[u]
            if (round(a[0], 4), round(a[1], 4)) > (round(b[0], 4), round(b[1], 4)):
                a, b = b, a
            edges.append((a, b))
        ux, uy = pts[u]
        for j in range(n):
            if not in_tree[j]:
                dx = pts[j][0] - ux
                dy = pts[j][1] - uy
                d2 = round(dx * dx + dy * dy, 8)
                if d2 < best_dist[j] or (d2 == best_dist[j] and u < parent[j]):
                    best_dist[j] = d2
                    parent[j] = u
    edges.sort(key=lambda e: (round(e[0][0], 4), round(e[0][1], 4), round(e[1][0], 4), round(e[1][1], 4)))
    return edges


def _compute_net_hpwl_and_crossings(
    all_pads: list[dict[str, Any]],
    active_refs: set[str],
    diff_nets: set[str],
) -> tuple[dict[str, float], float, int, int, list[dict[str, Any]]]:
    """Deterministic HPWL, weighted HPWL, multipin count, and MST ratsnest crossings for ``active_refs``."""
    net_pts_seen: dict[str, dict[tuple[int, int], tuple[float, float]]] = collections.defaultdict(dict)
    for pad in all_pads:
        ref = str(pad["ref"])
        if ref not in active_refs:
            continue
        net = str(pad.get("net") or "").strip()
        if not net or _NC_NET_RE.match(net):
            continue
        ax, ay = float(pad["c"][0]), float(pad["c"][1])
        key = (int(round(ax * 1000.0)), int(round(ay * 1000.0)))
        prev = net_pts_seen[net].get(key)
        cand = (round(ax, 5), round(ay, 5))
        if prev is None or cand < prev:
            net_pts_seen[net][key] = cand

    hpwl_buckets: dict[str, float] = {
        "diff_pair": 0.0,
        "clock": 0.0,
        "analog": 0.0,
        "power": 0.0,
        "signal": 0.0,
        "gnd": 0.0,
    }
    weighted_hpwl = 0.0
    multipin_net_count = 0
    mst_edges: list[dict[str, Any]] = []

    for net in sorted(net_pts_seen.keys()):
        pt_map = net_pts_seen[net]
        pts = sorted(pt_map.values(), key=lambda p: (round(p[0], 4), round(p[1], 4)))
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        hpwl = (max(xs) - min(xs)) + (max(ys) - min(ys))
        bucket = _classify_net_bucket(net, diff_nets)
        hpwl_buckets[bucket] += hpwl
        if bucket == "gnd":
            continue
        multipin_net_count += 1
        weighted_hpwl += hpwl * HPWL_WEIGHTS[bucket]
        for a, b in _prim_mst_edges(pts):
            if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-4:
                mst_edges.append({"net": net, "bucket": bucket, "a": a, "b": b})

    mst_edges.sort(
        key=lambda e: (
            e["net"],
            round(e["a"][0], 4),
            round(e["a"][1], 4),
            round(e["b"][0], 4),
            round(e["b"][1], 4),
        )
    )

    crossings = 0
    if len(mst_edges) >= 2:
        lines = [LineString([e["a"], e["b"]]) for e in mst_edges]
        tree = STRtree(lines)
        try:
            left_idx, right_idx = tree.query(lines, predicate="crosses")
            for li, ri in zip(left_idx.tolist(), right_idx.tolist()):
                if ri <= li:
                    continue
                if mst_edges[li]["net"] != mst_edges[ri]["net"]:
                    crossings += 1
        except Exception:
            for i, ls in enumerate(lines):
                for j in tree.query(ls, predicate="crosses"):
                    jj = int(j)
                    if jj > i and mst_edges[i]["net"] != mst_edges[jj]["net"]:
                        crossings += 1

    return hpwl_buckets, weighted_hpwl, multipin_net_count, crossings, mst_edges


def _compute_routability(
    board: dict[str, Any],
    all_pads: list[dict[str, Any]],
    active_refs: set[str],
    comps_info: dict[str, dict[str, Any]],
    outline_poly: Polygon | None,
    min_courtyard_gap_mm: float,
    density_target_pct: float,
    overlapping_pairs: set[tuple[str, str]],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], set[str]]:
    """Compute weighted HPWL, MST ratsnest crossings, density, and tight rework gaps."""
    try:
        detected_pairs = auto_detect_diff_pairs(board)
    except Exception:
        detected_pairs = []
    diff_nets: set[str] = set()
    for np_name, nn_name in detected_pairs:
        diff_nets.add(str(np_name))
        diff_nets.add(str(nn_name))

    hpwl_buckets, weighted_hpwl, multipin_net_count, crossings, mst_edges = (
        _compute_net_hpwl_and_crossings(all_pads, active_refs, diff_nets)
    )

    total_hpwl = (
        hpwl_buckets["diff_pair"]
        + hpwl_buckets["clock"]
        + hpwl_buckets["analog"]
        + hpwl_buckets["power"]
        + hpwl_buckets["signal"]
    )

    # Board area & per-side occupancy density
    outline_present = outline_poly is not None and float(outline_poly.area) > 1e-6
    if outline_present and outline_poly is not None:
        board_area = float(outline_poly.area)
    else:
        non_mtg_polys = [i["poly"] for i in comps_info.values() if i["zone"] != "MOUNTING"]
        if non_mtg_polys:
            minx, miny, maxx, maxy = unary_union(non_mtg_polys).bounds
            board_area = max(1.0, (maxx - minx + 2.0) * (maxy - miny + 2.0))
        else:
            board_area = 1.0

    side_polys: dict[str, list[dict[str, Any]]] = {"TOP": [], "BOT": []}
    for ref, info in comps_info.items():
        if info["zone"] == "MOUNTING":
            continue
        side_polys.setdefault(info["side"], []).append(info)

    def _side_density(side: str) -> float:
        polys = [it["poly"] for it in side_polys.get(side, [])]
        if not polys or board_area <= 1e-6:
            return 0.0
        try:
            area = float(unary_union(polys).area)
        except Exception:
            area = sum(float(p.area) for p in polys)
        return (area / board_area) * 100.0

    top_density = _side_density("TOP")
    bot_density = _side_density("BOT")
    max_side_density = max(top_density, bot_density)

    # Neighbor rework gaps (positive distances between non-overlapping, non-nested same-side comps)
    min_gap: float | None = None
    tight_gap_pairs: list[dict[str, Any]] = []
    search_r = max(float(min_courtyard_gap_mm), 0.5) + 0.05

    for side in ("TOP", "BOT"):
        items = side_polys.get(side, [])
        if len(items) < 2:
            continue
        geoms = [it["poly"] for it in items]
        tree = STRtree(geoms)
        seen_pairs: set[tuple[int, int]] = set()
        for i, a in enumerate(items):
            for j_raw in tree.query(a["poly"].buffer(search_r)):
                j = int(j_raw)
                if j <= i:
                    continue
                if (i, j) in seen_pairs:
                    continue
                seen_pairs.add((i, j))
                b = items[j]
                pkey = tuple(sorted((a["ref"], b["ref"])))
                if pkey in overlapping_pairs:
                    continue
                inter = a["poly"].intersection(b["poly"])
                inter_area = float(inter.area) if not inter.is_empty else 0.0
                if inter_area > 0.01:
                    continue
                if _is_intentional_nested(a["ref"], a["comp"], a["poly"], b["ref"], b["comp"], b["poly"], inter_area):
                    continue
                dist = float(a["poly"].distance(b["poly"]))
                if dist > 1e-6 and (min_gap is None or dist < min_gap):
                    min_gap = dist
                if dist < float(min_courtyard_gap_mm) - 1e-6:
                    ca, cb = a["poly"].centroid, b["poly"].centroid
                    tight_gap_pairs.append(
                        {
                            "ref_a": pkey[0],
                            "ref_b": pkey[1],
                            "side": side,
                            "gap_mm": _r4(dist),
                            "min_required_mm": _r4(min_courtyard_gap_mm),
                            "x": _r4(0.5 * (ca.x + cb.x)),
                            "y": _r4(0.5 * (ca.y + cb.y)),
                        }
                    )

        # If all neighbors are farther than search_r, compute true global min via query_nearest
        if min_gap is None:
            for i, a in enumerate(items):
                try:
                    try:
                        raw_res = tree.query_nearest(a["poly"], all_matches=True, exclusive=True)
                    except TypeError:
                        raw_res = tree.query_nearest(a["poly"], all_matches=True)
                    cand_idxs = [int(v) for v in raw_res.tolist() if int(v) != i]
                except Exception:
                    cand_idxs = [k for k in range(len(items)) if k != i]
                best_i_dist: float | None = None
                for j in cand_idxs:
                    b = items[j]
                    pkey = tuple(sorted((a["ref"], b["ref"])))
                    if pkey in overlapping_pairs:
                        continue
                    dist = float(a["poly"].distance(b["poly"]))
                    if dist > 1e-6 and (best_i_dist is None or dist < best_i_dist):
                        best_i_dist = dist
                if best_i_dist is not None and (min_gap is None or best_i_dist < min_gap):
                    min_gap = best_i_dist

    tight_gap_pairs.sort(key=lambda r: (r["gap_mm"], r["ref_a"], r["ref_b"]))

    routability = {
        "multipin_net_count": multipin_net_count,
        "total_hpwl_mm": _r4(total_hpwl),
        "signal_hpwl_mm": _r4(hpwl_buckets["signal"]),
        "diff_pair_hpwl_mm": _r4(hpwl_buckets["diff_pair"]),
        "power_hpwl_mm": _r4(hpwl_buckets["power"]),
        "analog_hpwl_mm": _r4(hpwl_buckets["analog"]),
        "clock_hpwl_mm": _r4(hpwl_buckets["clock"]),
        "gnd_hpwl_mm": _r4(hpwl_buckets["gnd"]),
        "weighted_hpwl_mm": _r4(weighted_hpwl),
        "ratsnest_crossings": crossings,
        "board_area_mm2": _r4(board_area),
        "outline_present": outline_present,
        "top_density_pct": round(top_density, 2),
        "bot_density_pct": round(bot_density, 2),
        "max_side_density_pct": round(max_side_density, 2),
        "density_target_pct": round(float(density_target_pct), 2),
        "density_within_target": max_side_density <= float(density_target_pct),
        "min_neighbor_gap_mm": _r4(min_gap) if min_gap is not None else None,
        "tight_gap_count": len(tight_gap_pairs),
        "tight_gap_pairs": tight_gap_pairs,
    }
    return routability, mst_edges, tight_gap_pairs, diff_nets


def _is_active_ic_or_regulator(info: dict[str, Any], comp_pads: list[dict[str, Any]]) -> bool:
    """Return True if a component is an active IC, power regulator, or connector."""
    ref = info["ref"]
    zone = info["zone"]
    # Small 2-pin discrete protection/ESD/Schottky diodes are allowed behind connectors if clear of TH slots
    if _DIODE_REF_RE.match(ref) and len(comp_pads) <= 2 and float(info["poly"].area) <= 4.0:
        return False
    if zone in ("MCU_DIG", "POWER_SW", "ANALOG_SENS", "RF", "CLOCK", "CONNECTOR", "HMI_DISPLAY"):
        return True
    if _IC_REF_RE.match(ref) or _REGULATOR_REF_RE.match(ref):
        return True
    meta = _comp_meta_text(info["comp"])
    if _LDO_META_RE.search(meta) or _POWER_IC_META_RE.search(meta):
        return True
    # Catch 4+ pin active packages (SON/QFN/SOIC/SOT-23-5/6) that aren't passives/arrays/diodes/LEDs
    if len(comp_pads) >= 4 and not (
        _PASSIVE_REF_RE.match(ref)
        or _DIODE_REF_RE.match(ref)
        or _LED_REF_RE.match(ref)
        or _MOUNTING_REF_RE.match(ref)
        or _H_MOUNTING_REF_RE.match(ref)
    ):
        return True
    return False


def _connector_effective_edge_dist(
    conn: dict[str, Any],
    outline_poly: Polygon,
    body_db: dict[str, list[Any]] | None,
    placements: dict[str, Any],
) -> tuple[float, float, str]:
    """Compute raw 2D and 3D-envelope-aware edge distance (mm) for a connector."""
    ext = outline_poly.exterior
    body = conn["poly"]
    raw_dist = float(body.distance(ext))
    eff_dist = raw_dist
    source = "2d_body"
    comp = conn["comp"]
    ref = conn["ref"]
    ov = placements.get(ref)

    # 1. Explicit 3D body_db entry for this footprint
    pkg = str(comp.get("pkg") or "")
    if body_db and pkg and pkg in body_db:
        polys_3d: list[Polygon] = [body]
        for raw_entry in body_db.get(pkg) or []:
            norm = _normalize_body_entry(raw_entry)
            if norm is None:
                continue
            pts = transform_body_to_board(comp, norm["pts"], placement=ov)
            try:
                p3 = Polygon(pts)
                if not p3.is_valid:
                    p3 = p3.buffer(0)
                if not p3.is_empty and float(p3.area) > 1e-6:
                    polys_3d.append(p3)
            except Exception:
                continue
        if len(polys_3d) > 1:
            env = unary_union(polys_3d)
            d3 = float(env.distance(ext))
            if d3 < eff_dist - 1e-6:
                eff_dist = d3
                source = "body_3d_poly"
            return raw_dist, eff_dist, source

    # 2. Explicit per-component 3D / shell outline polygon
    for key, is_local in (
        ("shell_outline", False),
        ("body_3d_outline", False),
        ("envelope_3d_outline", False),
        ("local_shell_outline", True),
    ):
        spec = comp.get(key)
        if isinstance(spec, (list, tuple)) and len(spec) >= 3:
            try:
                if is_local:
                    raw_loc = [(float(p[0]), float(p[1])) for p in spec]
                    pts = transform_local_points(comp, raw_loc, placement=ov)
                    p3 = Polygon(pts)
                else:
                    p3 = _poly_from_spec(spec)
                if p3 is not None and not p3.is_empty and float(p3.area) > 1e-6:
                    d3 = float(unary_union([body, p3]).distance(ext))
                    if d3 < eff_dist - 1e-6:
                        eff_dist = d3
                        source = "body_3d_poly"
                    return raw_dist, eff_dist, source
            except Exception:
                pass

    # 3. Model bounding dimensions (explicit model_size_mm / envelope_3d_mm or EasyEDA 3D Model Transform)
    dims_mm: list[float] = []
    for key in ("model_size_mm", "envelope_3d_mm", "body_3d_size_mm"):
        raw_sz = comp.get(key)
        if isinstance(raw_sz, dict):
            for dk in ("w", "width", "depth", "depth_mm", "l", "length", "h", "height"):
                if raw_sz.get(dk) is not None:
                    try:
                        v = float(raw_sz[dk])
                        if math.isfinite(v) and v > 0.1:
                            dims_mm.append(v)
                    except (TypeError, ValueError):
                        pass
            if len(dims_mm) >= 2:
                break
        elif isinstance(raw_sz, (list, tuple)) and len(raw_sz) >= 2:
            try:
                cand_d = [float(v) for v in raw_sz[:3] if float(v) > 0.1]
                if len(cand_d) >= 2:
                    dims_mm = cand_d
                    break
            except (TypeError, ValueError):
                pass

    if not dims_mm:
        params = comp.get("params")
        if isinstance(params, dict):
            tf = params.get("3D Model Transform") or params.get("3d_model_transform")
            if isinstance(tf, str) and "," in tf:
                toks = [t.strip() for t in tf.split(",")]
                if len(toks) >= 3:
                    try:
                        cand_d = [abs(float(toks[i])) * 0.0254 for i in range(3)]
                        cand_d = [v for v in cand_d if math.isfinite(v) and v > 0.1]
                        if len(cand_d) >= 2:
                            dims_mm = cand_d
                    except (TypeError, ValueError):
                        pass

    if len(dims_mm) >= 2:
        dims_sorted = sorted(dims_mm, reverse=True)
        # Two largest dimensions are the horizontal shell footprint (width x mating depth)
        model_depth = dims_sorted[1]
        bminx, bminy, bmaxx, bmaxy = body.bounds
        bw_b = max(0.0, bmaxx - bminx)
        bh_b = max(0.0, bmaxy - bminy)
        body_short = min(bw_b, bh_b)
        if model_depth > body_short + 0.5:
            c_pt = body.centroid
            edge_pt = ext.interpolate(ext.project(c_pt))
            vx = abs(edge_pt.x - c_pt.x)
            vy = abs(edge_pt.y - c_pt.y)
            facing_edge = (bw_b <= bh_b and vx >= vy) or (bh_b <= bw_b and vy >= vx)
            if facing_edge:
                extra_depth = max(0.0, model_depth - body_short)
                d3 = max(0.0, raw_dist - extra_depth)
                if d3 < eff_dist - 1e-6:
                    eff_dist = d3
                    source = "3d_model_envelope"

    return raw_dist, eff_dist, source


def _largest_empty_band_fraction(
    intervals: list[tuple[float, float]],
    lo: float,
    hi: float,
) -> tuple[float, tuple[float, float] | None]:
    """Return (largest_uncovered_fraction, (gap_lo, gap_hi)) of [lo, hi]."""
    span = hi - lo
    if span <= 1e-6 or not intervals:
        return 0.0, None
    clipped: list[tuple[float, float]] = []
    for a, b in intervals:
        ca = max(lo, min(hi, float(a)))
        cb = max(lo, min(hi, float(b)))
        if cb > ca + 1e-6:
            clipped.append((ca, cb))
    if not clipped:
        return 1.0, (lo, hi)
    clipped.sort()
    merged: list[tuple[float, float]] = [clipped[0]]
    for a, b in clipped[1:]:
        pa, pb = merged[-1]
        if a <= pb + 1e-6:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))

    best_gap = 0.0
    best_range: tuple[float, float] | None = None
    cursor = lo
    for a, b in merged:
        if a - cursor > best_gap:
            best_gap = a - cursor
            best_range = (cursor, a)
        cursor = max(cursor, b)
    if hi - cursor > best_gap:
        best_gap = hi - cursor
        best_range = (cursor, hi)
    return min(1.0, max(0.0, best_gap / span)), best_range


def _compute_connector_backside_shadow(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    th_slot_min_clearance_mm: float = 1.0,
) -> dict[str, Any]:
    """Detect opposite-side components placed in the XY shadow of large/TH/recessed connectors."""
    flagged_connectors: list[dict[str, Any]] = []
    active_violations: list[dict[str, Any]] = []
    th_clearance_violations: list[dict[str, Any]] = []
    dense_shadow_violations: list[dict[str, Any]] = []
    connectors_checked = 0

    for ref in sorted(comps_info.keys()):
        conn = comps_info[ref]
        if conn["zone"] != "CONNECTOR":
            continue
        cpoly = conn["poly"]
        carea = float(cpoly.area)
        cpads = pads_by_ref.get(ref, [])
        th_pad_geoms = [
            p["g"]
            for p in cpads
            if (p.get("th") or float(p.get("hole", 0.0) or 0.0) > 1e-6)
            and p.get("g") is not None
            and not p["g"].is_empty
        ]
        has_th = len(th_pad_geoms) > 0
        meta = _comp_meta_text(conn["comp"])
        is_shadow_connector = has_th or carea >= 25.0 or (
            carea >= 12.0 and bool(_RECESSED_CONN_META_RE.search(meta))
        )
        if not is_shadow_connector:
            continue

        connectors_checked += 1
        shadow_comps: list[dict[str, Any]] = []
        overlap_polys: list[Polygon] = []
        active_refs: list[str] = []
        th_close_refs: list[str] = []

        for oref in sorted(comps_info.keys()):
            other = comps_info[oref]
            if oref == ref or other["zone"] == "MOUNTING" or other["side"] == conn["side"]:
                continue
            if not cpoly.intersects(other["poly"]):
                continue
            inter = cpoly.intersection(other["poly"])
            iarea = float(inter.area) if not inter.is_empty else 0.0
            if iarea <= 0.01:
                continue
            overlap_polys.append(inter)
            oarea = max(float(other["poly"].area), 1e-6)
            ov_ratio = min(1.0, iarea / oarea)
            min_th_d = (
                min(float(other["poly"].distance(tg)) for tg in th_pad_geoms)
                if th_pad_geoms
                else None
            )
            opads = pads_by_ref.get(oref, [])
            is_active = _is_active_ic_or_regulator(other, opads)
            ic = inter.centroid
            rec = {
                "ref": oref,
                "zone": other["zone"],
                "side": other["side"],
                "is_active": is_active,
                "overlap_mm2": _r4(iarea),
                "overlap_ratio": _r4(ov_ratio),
                "min_th_dist_mm": _r4(min_th_d) if min_th_d is not None else None,
                "x": _r4(ic.x),
                "y": _r4(ic.y),
            }
            shadow_comps.append(rec)

            if is_active and (ov_ratio >= 0.15 or iarea >= 0.5):
                active_refs.append(oref)
                active_violations.append(
                    {
                        "connector_ref": ref,
                        "connector_side": conn["side"],
                        "ref": oref,
                        "zone": other["zone"],
                        "side": other["side"],
                        "overlap_mm2": _r4(iarea),
                        "overlap_ratio": _r4(ov_ratio),
                        "min_th_dist_mm": _r4(min_th_d) if min_th_d is not None else None,
                        "x": _r4(ic.x),
                        "y": _r4(ic.y),
                    }
                )
            elif (
                not is_active
                and min_th_d is not None
                and min_th_d < float(th_slot_min_clearance_mm) - 1e-6
            ):
                th_close_refs.append(oref)
                th_clearance_violations.append(
                    {
                        "connector_ref": ref,
                        "connector_side": conn["side"],
                        "ref": oref,
                        "zone": other["zone"],
                        "side": other["side"],
                        "min_th_dist_mm": _r4(min_th_d),
                        "min_required_mm": _r4(th_slot_min_clearance_mm),
                        "x": _r4(ic.x),
                        "y": _r4(ic.y),
                    }
                )

        if shadow_comps:
            try:
                shadow_area = float(unary_union(overlap_polys).area)
            except Exception:
                shadow_area = sum(float(p.area) for p in overlap_polys)
            shadow_ratio = min(1.0, shadow_area / max(carea, 1e-6))
            is_dense = shadow_ratio >= 0.25 and len(shadow_comps) >= 4
            if is_dense:
                cc = cpoly.centroid
                dense_shadow_violations.append(
                    {
                        "connector_ref": ref,
                        "connector_side": conn["side"],
                        "shadow_comp_count": len(shadow_comps),
                        "shadow_area_mm2": _r4(shadow_area),
                        "shadow_area_ratio": _r4(shadow_ratio),
                        "x": _r4(cc.x),
                        "y": _r4(cc.y),
                    }
                )
            if active_refs or th_close_refs or is_dense:
                flagged_connectors.append(
                    {
                        "connector_ref": ref,
                        "connector_side": conn["side"],
                        "connector_area_mm2": _r4(carea),
                        "has_th_slots": has_th,
                        "shadow_comp_count": len(shadow_comps),
                        "shadow_area_mm2": _r4(shadow_area),
                        "shadow_area_ratio": _r4(shadow_ratio),
                        "active_shadow_refs": sorted(active_refs),
                        "th_close_refs": sorted(th_close_refs),
                        "shadow_comps": shadow_comps,
                    }
                )

    active_violations.sort(key=lambda r: (-r["overlap_mm2"], r["connector_ref"], r["ref"]))
    th_clearance_violations.sort(key=lambda r: (r["min_th_dist_mm"], r["connector_ref"], r["ref"]))
    dense_shadow_violations.sort(key=lambda r: (-r["shadow_area_ratio"], r["connector_ref"]))
    return {
        "connectors_checked": connectors_checked,
        "th_slot_min_clearance_mm": _r4(th_slot_min_clearance_mm),
        "flagged_connectors": flagged_connectors,
        "active_violations": active_violations,
        "th_clearance_violations": th_clearance_violations,
        "dense_shadow_violations": dense_shadow_violations,
        "violation_count": len(active_violations) + len(th_clearance_violations) + len(dense_shadow_violations),
    }


def _compute_fixed_tp_stubs(
    all_pads: list[dict[str, Any]],
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    diff_nets: set[str],
    *,
    hs_limit_mm: float = 3.0,
    general_limit_mm: float = 8.0,
) -> dict[str, Any]:
    """Measure stub distances from fixed test points (_FREE* TP pads and TP* comps) to nearest active pad."""
    tp_refs: set[str] = set()
    for ref, info in comps_info.items():
        if re.match(r"^TP(?:\d|_|$)", ref, re.IGNORECASE) or re.search(
            r"TEST.?POINT", str(info["comp"].get("pkg") or ""), re.IGNORECASE
        ):
            if len(pads_by_ref.get(ref, [])) <= 2:
                tp_refs.add(ref)

    # Index all active real-component pads (excluding synthetic _FREE* and TP* itself) by net
    active_pads_by_net: dict[str, list[tuple[str, str, float, float]]] = collections.defaultdict(list)
    for p in all_pads:
        ref = str(p["ref"])
        if ref.startswith("_") or ref not in comps_info or ref in tp_refs:
            continue
        net = str(p.get("net") or "").strip()
        if not net or _NC_NET_RE.match(net) or is_gnd_plane_net(net):
            continue
        active_pads_by_net[net].append(
            (ref, str(p.get("pin") or ""), float(p["c"][0]), float(p["c"][1]))
        )

    tp_entries: list[dict[str, Any]] = []
    # 1. Fixed _FREE* testpoint pads (non-GND, non-NC, TP-named or non-TH SMD pad)
    for p in all_pads:
        ref = str(p["ref"])
        if not ref.startswith("_"):
            continue
        net = str(p.get("net") or "").strip()
        if not net or _NC_NET_RE.match(net) or is_gnd_plane_net(net):
            continue
        pin = str(p.get("pin") or "").strip()
        is_th = bool(p.get("th")) or float(p.get("hole", 0.0) or 0.0) > 1e-6
        if not (_TP_PIN_RE.match(pin) or not is_th):
            continue
        layers = p.get("layers") or []
        side = "BOT" if ("BOT" in layers and "TOP" not in layers) else "TOP"
        tp_id = pin if _TP_PIN_RE.match(pin) else f"{ref}:{pin or net}"
        tp_entries.append(
            {
                "tp_id": tp_id,
                "source": "free_pad",
                "owner_ref": ref,
                "net": net,
                "side": side,
                "x": float(p["c"][0]),
                "y": float(p["c"][1]),
            }
        )

    # 2. Real TP* component pads
    for ref in sorted(tp_refs):
        info = comps_info[ref]
        for p in pads_by_ref.get(ref, []):
            net = str(p.get("net") or "").strip()
            if not net or _NC_NET_RE.match(net) or is_gnd_plane_net(net):
                continue
            tp_entries.append(
                {
                    "tp_id": ref,
                    "source": "tp_comp",
                    "owner_ref": ref,
                    "net": net,
                    "side": info["side"],
                    "x": float(p["c"][0]),
                    "y": float(p["c"][1]),
                }
            )

    details: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    within_count = 0

    for tp in sorted(tp_entries, key=lambda r: (r["tp_id"], r["net"], round(r["x"], 4), round(r["y"], 4))):
        cands = active_pads_by_net.get(tp["net"], [])
        if not cands:
            continue
        best_dist: float | None = None
        best_ref = ""
        best_pin = ""
        best_tx, best_ty = tp["x"], tp["y"]
        for cref, cpin, cx, cy in cands:
            d = math.hypot(tp["x"] - cx, tp["y"] - cy)
            if best_dist is None or d < best_dist - 1e-9 or (abs(d - best_dist) <= 1e-9 and (cref, cpin) < (best_ref, best_pin)):
                best_dist = d
                best_ref = cref
                best_pin = cpin
                best_tx, best_ty = cx, cy
        if best_dist is None:
            continue
        bucket = _classify_net_bucket(tp["net"], diff_nets)
        is_hs = bucket in ("diff_pair", "clock")
        limit = float(hs_limit_mm) if is_hs else float(general_limit_mm)
        ok = best_dist <= limit + 1e-6
        if ok:
            within_count += 1
        rec = {
            "tp_id": tp["tp_id"],
            "source": tp["source"],
            "net": tp["net"],
            "net_bucket": bucket,
            "is_high_speed": is_hs,
            "side": tp["side"],
            "x": _r4(tp["x"]),
            "y": _r4(tp["y"]),
            "target_x": _r4(best_tx),
            "target_y": _r4(best_ty),
            "nearest_ref": best_ref,
            "nearest_pin": best_pin,
            "stub_mm": _r4(best_dist),
            "limit_mm": _r4(limit),
            "within_limit": ok,
        }
        details.append(rec)
        if not ok:
            violations.append(rec)

    violations.sort(key=lambda r: (not r["is_high_speed"], -r["stub_mm"], r["tp_id"]))
    return {
        "tp_total": len(details),
        "tp_within_limit": within_count,
        "hs_limit_mm": _r4(hs_limit_mm),
        "general_limit_mm": _r4(general_limit_mm),
        "details": details,
        "violations": violations,
    }


def _compute_board_balance(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    outline_poly: Polygon | None,
    edge_aligned_conn_refs: set[str],
    *,
    empty_band_warn_frac: float = 0.35,
) -> dict[str, Any]:
    """Compute area-weighted centroid offset, contiguous empty board bands, and opposite-side stacking."""
    if outline_poly is not None and not outline_poly.is_empty:
        bminx, bminy, bmaxx, bmaxy = outline_poly.bounds
        bc = outline_poly.centroid
        bx_c, by_c = float(bc.x), float(bc.y)
    else:
        non_mtg = [i["poly"] for i in comps_info.values() if i["zone"] != "MOUNTING"]
        if non_mtg:
            u = unary_union(non_mtg)
            bminx, bminy, bmaxx, bmaxy = u.bounds
            bx_c, by_c = 0.5 * (bminx + bmaxx), 0.5 * (bminy + bmaxy)
        else:
            bminx, bminy, bmaxx, bmaxy = -1.0, -1.0, 1.0, 1.0
            bx_c, by_c = 0.0, 0.0

    bw = max(bmaxx - bminx, 1e-6)
    bh = max(bmaxy - bminy, 1e-6)

    # Interior components exclude MOUNTING and edge-aligned connectors
    interior: list[dict[str, Any]] = [
        comps_info[ref]
        for ref in sorted(comps_info.keys())
        if comps_info[ref]["zone"] != "MOUNTING" and ref not in edge_aligned_conn_refs
    ]

    weighted_centroid: list[float] | None = None
    centroid_offset_mm: float | None = None
    centroid_offset_x_mm: float | None = None
    centroid_offset_y_mm: float | None = None
    centroid_offset_ratio: float | None = None
    empty_x_frac = 0.0
    empty_y_frac = 0.0
    empty_x_range: tuple[float, float] | None = None
    empty_y_range: tuple[float, float] | None = None

    if interior:
        total_w = 0.0
        sum_x = 0.0
        sum_y = 0.0
        x_intervals: list[tuple[float, float]] = []
        y_intervals: list[tuple[float, float]] = []
        for info in interior:
            p = info["poly"]
            area = max(float(p.area), 0.05)
            c = p.centroid
            total_w += area
            sum_x += area * float(c.x)
            sum_y += area * float(c.y)
            ix0, iy0, ix1, iy1 = p.bounds
            x_intervals.append((ix0, ix1))
            y_intervals.append((iy0, iy1))
        cx_w = sum_x / total_w
        cy_w = sum_y / total_w
        dx = cx_w - bx_c
        dy = cy_w - by_c
        weighted_centroid = [_r4(cx_w), _r4(cy_w)]
        centroid_offset_x_mm = _r4(dx)
        centroid_offset_y_mm = _r4(dy)
        centroid_offset_mm = _r4(math.hypot(dx, dy))
        centroid_offset_ratio = _r4(max(abs(dx) / (0.5 * bw), abs(dy) / (0.5 * bh)))
        empty_x_frac, empty_x_range = _largest_empty_band_fraction(x_intervals, bminx, bmaxx)
        empty_y_frac, empty_y_range = _largest_empty_band_fraction(y_intervals, bminy, bmaxy)

    # Opposite-side body-to-body overlaps (TOP vs BOT, excluding MOUNTING)
    top_items = [comps_info[r] for r in sorted(comps_info.keys()) if comps_info[r]["side"] == "TOP" and comps_info[r]["zone"] != "MOUNTING"]
    bot_items = [comps_info[r] for r in sorted(comps_info.keys()) if comps_info[r]["side"] == "BOT" and comps_info[r]["zone"] != "MOUNTING"]
    opp_overlaps: list[dict[str, Any]] = []
    active_opp_count = 0
    if top_items and bot_items:
        bot_tree = STRtree([it["poly"] for it in bot_items])
        for t in top_items:
            t_active = _is_active_ic_or_regulator(t, pads_by_ref.get(t["ref"], [])) or bool(_LED_REF_RE.match(t["ref"])) or t["ref"].upper().startswith("RGB")
            for j_raw in bot_tree.query(t["poly"]):
                b = bot_items[int(j_raw)]
                if not t["poly"].intersects(b["poly"]):
                    continue
                inter = t["poly"].intersection(b["poly"])
                iarea = float(inter.area) if not inter.is_empty else 0.0
                if iarea <= 0.05:
                    continue
                b_active = _is_active_ic_or_regulator(b, pads_by_ref.get(b["ref"], [])) or bool(_LED_REF_RE.match(b["ref"])) or b["ref"].upper().startswith("RGB")
                involves_active = t_active or b_active
                if involves_active:
                    active_opp_count += 1
                ic = inter.centroid
                opp_overlaps.append(
                    {
                        "top_ref": t["ref"],
                        "bot_ref": b["ref"],
                        "top_zone": t["zone"],
                        "bot_zone": b["zone"],
                        "overlap_mm2": _r4(iarea),
                        "involves_active_or_led": involves_active,
                        "x": _r4(ic.x),
                        "y": _r4(ic.y),
                    }
                )
    opp_overlaps.sort(key=lambda r: (-r["overlap_mm2"], r["top_ref"], r["bot_ref"]))

    max_empty_frac = max(empty_x_frac, empty_y_frac)
    empty_axis: str | None = None
    empty_range_out: list[float] | None = None
    if max_empty_frac > 1e-6:
        if empty_y_frac >= empty_x_frac:
            empty_axis = "y"
            empty_range_out = [_r4(empty_y_range[0]), _r4(empty_y_range[1])] if empty_y_range else None
        else:
            empty_axis = "x"
            empty_range_out = [_r4(empty_x_range[0]), _r4(empty_x_range[1])] if empty_x_range else None

    imbalanced = (
        len(interior) >= 4
        and max_empty_frac >= float(empty_band_warn_frac) - 1e-6
        and (len(opp_overlaps) >= 2 or active_opp_count >= 1)
    )

    return {
        "interior_comp_count": len(interior),
        "top_comp_count": len(top_items),
        "bot_comp_count": len(bot_items),
        "board_center_mm": [_r4(bx_c), _r4(by_c)],
        "weighted_centroid_mm": weighted_centroid,
        "centroid_offset_mm": centroid_offset_mm,
        "centroid_offset_x_mm": centroid_offset_x_mm,
        "centroid_offset_y_mm": centroid_offset_y_mm,
        "centroid_offset_ratio": centroid_offset_ratio,
        "empty_x_band_frac": _r4(empty_x_frac),
        "empty_y_band_frac": _r4(empty_y_frac),
        "max_empty_band_frac": _r4(max_empty_frac),
        "empty_band_axis": empty_axis,
        "empty_band_range_mm": empty_range_out,
        "opposite_side_overlap_count": len(opp_overlaps),
        "active_opposite_overlap_count": active_opp_count,
        "opposite_side_overlaps": opp_overlaps,
        "imbalanced": imbalanced,
    }


def _compute_fastener_envelope(
    mounting_holes: list[dict[str, Any]],
    comps_info: dict[str, dict[str, Any]],
    outline_poly: Polygon | None,
    *,
    connector_clearance_min_mm: float = 0.5,
) -> dict[str, Any]:
    """Audit fastener head overlap, board-edge protrusion, and adjacent connector clearance."""
    head_overlaps: list[dict[str, Any]] = []
    head_protrusions: list[dict[str, Any]] = []
    connector_clearances: list[dict[str, Any]] = []
    fasteners_out: list[dict[str, Any]] = []

    connectors = [
        comps_info[r]
        for r in sorted(comps_info.keys())
        if comps_info[r]["zone"] == "CONNECTOR"
    ]

    # Pairwise same-side fastener-to-fastener head overlap
    min_ff_gap: dict[int, float] = {}
    for i in range(len(mounting_holes)):
        a = mounting_holes[i]
        for j in range(i + 1, len(mounting_holes)):
            b = mounting_holes[j]
            same_side = (a["side"] == b["side"]) or a["side"] == "BOTH" or b["side"] == "BOTH"
            if not same_side:
                continue
            # Do not report mutual head-to-head overlaps when neither hole declares a fastener spec
            # (avoids spurious overlaps on unannotated free pads, testpoints, locating pins, and alignment NPTHs).
            if a.get("head_source") == "default" and b.get("head_source") == "default":
                continue
            cdist = math.hypot(a["x"] - b["x"], a["y"] - b["y"])
            sum_r = float(a["keepout_r"]) + float(b["keepout_r"])
            gap = cdist - sum_r
            if i not in min_ff_gap or gap < min_ff_gap[i]:
                min_ff_gap[i] = gap
            if j not in min_ff_gap or gap < min_ff_gap[j]:
                min_ff_gap[j] = gap
            if gap < -0.02:
                ra, rb = sorted((a["ref"], b["ref"]))
                side_lbl = a["side"] if a["side"] == b["side"] else "BOTH"
                head_overlaps.append(
                    {
                        "ref_a": ra,
                        "ref_b": rb,
                        "side": side_lbl,
                        "center_dist_mm": _r4(cdist),
                        "sum_radii_mm": _r4(sum_r),
                        "overlap_mm": _r4(-gap),
                        "x": _r4(0.5 * (a["x"] + b["x"])),
                        "y": _r4(0.5 * (a["y"] + b["y"])),
                    }
                )

    for idx, mh in enumerate(mounting_holes):
        hpoly = mh["poly"]
        edge_margin: float | None = None
        if outline_poly is not None:
            if outline_poly.contains(hpoly):
                edge_margin = float(hpoly.distance(outline_poly.exterior))
            else:
                outside = hpoly.difference(outline_poly)
                if not outside.is_empty and float(outside.area) > 1e-4:
                    out_pts = _iter_geom_coords(outside)
                    prot = max((float(outline_poly.distance(Point(px, py))) for px, py in out_pts), default=0.0)
                    edge_margin = -prot
                    if prot > 0.15:
                        oc = outside.centroid
                        head_protrusions.append(
                            {
                                "ref": mh["ref"],
                                "side": mh["side"],
                                "fastener_spec": mh["fastener_spec"],
                                "head_dia_mm": _r4(mh["keepout_d"]),
                                "protrusion_mm": _r4(prot),
                                "x": _r4(oc.x),
                                "y": _r4(oc.y),
                            }
                        )
                else:
                    edge_margin = 0.0

        min_conn_gap: float | None = None
        for conn in connectors:
            if mh["side"] != "BOTH" and conn["side"] != mh["side"]:
                continue
            d = float(hpoly.distance(conn["poly"]))
            if min_conn_gap is None or d < min_conn_gap:
                min_conn_gap = d
            if 1e-6 < d < float(connector_clearance_min_mm) - 1e-6:
                cc = conn["poly"].centroid
                connector_clearances.append(
                    {
                        "fastener_ref": mh["ref"],
                        "connector_ref": conn["ref"],
                        "side": conn["side"],
                        "gap_mm": _r4(d),
                        "min_required_mm": _r4(connector_clearance_min_mm),
                        "x": _r4(0.5 * (mh["x"] + cc.x)),
                        "y": _r4(0.5 * (mh["y"] + cc.y)),
                    }
                )

        fasteners_out.append(
            {
                "ref": mh["ref"],
                "side": mh["side"],
                "fastener_spec": mh["fastener_spec"],
                "head_dia_mm": _r4(mh["keepout_d"]),
                "head_source": mh["head_source"],
                "drill_mm": _r4(mh["drill_mm"]),
                "edge_margin_mm": _r4(edge_margin) if edge_margin is not None else None,
                "min_fastener_gap_mm": _r4(min_ff_gap[idx]) if idx in min_ff_gap else None,
                "min_connector_gap_mm": _r4(min_conn_gap) if min_conn_gap is not None else None,
            }
        )

    head_overlaps.sort(key=lambda r: (-r["overlap_mm"], r["ref_a"], r["ref_b"]))
    head_protrusions.sort(key=lambda r: (-r["protrusion_mm"], r["ref"]))
    connector_clearances.sort(key=lambda r: (r["gap_mm"], r["fastener_ref"], r["connector_ref"]))
    return {
        "fasteners": fasteners_out,
        "head_overlaps": head_overlaps,
        "head_protrusions": head_protrusions,
        "connector_clearances": connector_clearances,
        "violation_count": len(head_overlaps) + len(head_protrusions) + len(connector_clearances),
    }


def _is_tactile_switch(ref: str, comp: dict[str, Any]) -> bool:
    sref = str(ref or "").strip()
    meta = _comp_meta_text(comp)
    if _ROTARY_META_RE.search(meta) or _ROTARY_REF_RE.match(sref):
        return False
    if _PASSIVE_REF_RE.match(sref) or _IC_REF_RE.match(sref) or _CAP_REF_RE.match(sref):
        return False
    if _TACTILE_BTN_REF_RE.match(sref):
        return True
    if _TACTILE_BTN_META_RE.search(meta) and len(comp.get("pads") or []) <= 6:
        return True
    return False


def _is_rotary_encoder(ref: str, comp: dict[str, Any], body_area: float) -> bool:
    sref = str(ref or "").strip()
    meta = _comp_meta_text(comp)
    if _IC_REF_RE.match(sref) or _CAP_REF_RE.match(sref) or re.match(r"^(?:R|RN|L|D|FB|LED)(?:\d|_|$)", sref, re.IGNORECASE):
        return False
    if _ROTARY_EXCLUDE_META_RE.search(meta):
        return False
    if not (_ROTARY_META_RE.search(meta) or _ROTARY_REF_RE.match(sref)):
        return False
    has_th = any(bool(p.get("th")) or float(p.get("hole", 0.0) or 0.0) > 1e-6 for p in (comp.get("pads") or []))
    return has_th or body_area >= 40.0


def _is_rf_coax_connector(ref: str, comp: dict[str, Any]) -> bool:
    sref = str(ref or "").strip()
    pkg = str(comp.get("pkg") or "")
    meta = _comp_meta_text(comp)
    n_pads = len(comp.get("pads") or [])
    if _CAP_REF_RE.match(sref) or re.match(r"^(?:R|RN|L|D|FB|LED|C)(?:\d|_|$)", sref, re.IGNORECASE):
        return False
    if _is_smd_diode_pkg(pkg, n_pads):
        return False
    if _RF_COAX_PKG_RE.search(pkg):
        return True
    if _RF_CONN_META_RE.search(pkg) or _RF_CONN_REF_RE.match(sref):
        if _IC_REF_RE.match(sref) and not _RF_CONN_META_RE.search(pkg):
            return False
        return True
    if _RF_CONN_META_RE.search(meta) and not _IC_REF_RE.match(sref):
        return True
    return False


def _compute_local_bypass_and_ic_decap(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    all_pads: list[dict[str, Any]],
    ic_refs: set[str],
    *,
    bypass_max_mm: float = 3.0,
    ic_pin_decap_max_mm: float = 10.0,
    sw_input_decap_max_mm: float = 7.0,
    sw_ic_ind_pwr_nets: dict[str, set[str]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Audit internal-regulator/VREF local bypass caps and per-IC power-pin decap coverage."""
    # Index all active component pads by net
    net_to_pads: dict[str, list[tuple[str, str, float, float]]] = collections.defaultdict(list)
    decap_pads_by_rail: dict[str, list[tuple[str, float, float]]] = collections.defaultdict(list)
    for info in comps_info.values():
        ref = info["ref"]
        cpads = pads_by_ref.get(ref, [])
        for p in cpads:
            net = str(p.get("net") or "").strip()
            if not net or _NC_NET_RE.match(net):
                continue
            net_to_pads[net].append((ref, str(p.get("pin") or ""), float(p["c"][0]), float(p["c"][1])))
        if info["zone"] == "DECAP":
            for p in cpads:
                net = str(p.get("net") or "").strip()
                if net and is_power_or_gnd_net(net) and not is_gnd_plane_net(net):
                    decap_pads_by_rail[net].append((ref, float(p["c"][0]), float(p["c"][1])))

    # 1. Local internal-regulator (V3/VCAP/VREG/...) and private 2-pad IC NR/bypass caps
    bypass_details: list[dict[str, Any]] = []
    bypass_violations: list[dict[str, Any]] = []
    bypass_within = 0
    for ref in sorted(comps_info.keys()):
        info = comps_info[ref]
        if not _CAP_REF_RE.match(ref) or info["zone"] == "DECAP":
            continue
        cpads = pads_by_ref.get(ref, [])
        if len(cpads) != 2:
            continue
        nets = [str(p.get("net") or "").strip() for p in cpads]
        if not all(nets) or len(set(nets)) != 2:
            continue
        gnd_idx = [i for i, n in enumerate(nets) if is_gnd_plane_net(n)]
        if len(gnd_idx) != 1:
            continue
        sig_idx = 1 - gnd_idx[0]
        sig_net = nets[sig_idx]
        if _NC_NET_RE.match(sig_net) or _CLOCK_NET_RE.search(sig_net) or is_power_or_gnd_net(sig_net):
            continue
        peers = [rec for rec in net_to_pads.get(sig_net, []) if rec[0] != ref]
        if not peers:
            continue
        ic_peers = [rec for rec in peers if rec[0] in ic_refs]
        if not ic_peers:
            continue
        all_on_net = len(peers) + 1
        is_named_int_reg = bool(_INTERNAL_REG_NET_RE.search(sig_net)) and all_on_net <= 4
        is_private_nr_cap = (
            all_on_net == 2
            and len(ic_peers) == 1
            and not _CTRL_SUFFIX_RE.search(sig_net)
            and not _BYPASS_EXCLUDE_NET_RE.search(sig_net)
            and not _RF_NET_RE.search(sig_net)
        )
        if not (is_named_int_reg or is_private_nr_cap):
            continue
        cx, cy = float(cpads[sig_idx]["c"][0]), float(cpads[sig_idx]["c"][1])
        best_d: float | None = None
        best_ic = ""
        best_pin = ""
        for iref, ipin, ix, iy in ic_peers:
            d = math.hypot(cx - ix, cy - iy)
            if best_d is None or d < best_d:
                best_d = d
                best_ic = iref
                best_pin = ipin
        if best_d is None:
            continue
        ok = best_d <= float(bypass_max_mm) + 1e-6
        if ok:
            bypass_within += 1
        rec = {
            "ref": ref,
            "net": sig_net,
            "kind": "internal_reg" if is_named_int_reg else "vref_nr_bypass",
            "nearest_ic": best_ic,
            "nearest_pin": best_pin,
            "dist_mm": _r4(best_d),
            "limit_mm": _r4(bypass_max_mm),
            "within_limit": ok,
            "x": _r4(cx),
            "y": _r4(cy),
        }
        bypass_details.append(rec)
        if not ok:
            bypass_violations.append(rec)
    bypass_violations.sort(key=lambda r: (-r["dist_mm"], r["ref"]))

    # 2. Per-IC power-pin coverage (only on rails that actually HAVE decap(s) in the BOM)
    ic_pin_max: float | None = None
    ic_pin_checked = 0
    ic_pin_far_count = 0
    ic_rail_worst: list[dict[str, Any]] = []
    ic_rail_violations: list[dict[str, Any]] = []

    ind_pwr_map = sw_ic_ind_pwr_nets or {}
    for ref in sorted(ic_refs):
        info = comps_info[ref]
        zone = info["zone"]
        cpads = pads_by_ref.get(ref, [])
        if zone == "HMI_DISPLAY":
            continue
        if zone not in ("MCU_DIG", "ANALOG_SENS", "RF", "POWER_SW") and len(cpads) < 8:
            continue
        ind_rails = ind_pwr_map.get(ref) if zone == "POWER_SW" else None
        worst_by_rail: dict[str, dict[str, Any]] = {}
        for p in cpads:
            rail = str(p.get("net") or "").strip()
            if not rail or not is_power_or_gnd_net(rail) or is_gnd_plane_net(rail):
                continue
            caps = decap_pads_by_rail.get(rail)
            if not caps:
                continue
            px, py = float(p["c"][0]), float(p["c"][1])
            best_d = None
            best_cap = ""
            for cref, dx, dy in caps:
                d = math.hypot(px - dx, py - dy)
                if best_d is None or d < best_d:
                    best_d = d
                    best_cap = cref
            if best_d is None:
                continue
            is_sw_input_rail = bool(ind_rails) and rail not in ind_rails
            rail_limit = (
                min(float(ic_pin_decap_max_mm), float(sw_input_decap_max_mm))
                if is_sw_input_rail
                else float(ic_pin_decap_max_mm)
            )
            ic_pin_checked += 1
            if ic_pin_max is None or best_d > ic_pin_max:
                ic_pin_max = best_d
            is_far = best_d > rail_limit + 1e-6
            if is_far:
                ic_pin_far_count += 1
            prev = worst_by_rail.get(rail)
            if prev is None or best_d > prev["dist_mm"]:
                worst_by_rail[rail] = {
                    "ic_ref": ref,
                    "zone": zone,
                    "rail": rail,
                    "pin": str(p.get("pin") or ""),
                    "nearest_decap": best_cap,
                    "dist_mm": _r4(best_d),
                    "limit_mm": _r4(rail_limit),
                    "far": is_far,
                    "x": _r4(px),
                    "y": _r4(py),
                }
        for rail in sorted(worst_by_rail.keys()):
            row = worst_by_rail[rail]
            ic_rail_worst.append(row)
            if row["far"]:
                ic_rail_violations.append(row)
    ic_rail_violations.sort(key=lambda r: (-r["dist_mm"], r["ic_ref"], r["rail"]))

    bypass_summary = {
        "total": len(bypass_details),
        "within_limit": bypass_within,
        "far_count": len(bypass_violations),
        "limit_mm": _r4(bypass_max_mm),
        "details": bypass_details,
        "violations": bypass_violations,
    }
    ic_decap_summary = {
        "pins_checked": ic_pin_checked,
        "max_mm": _r4(ic_pin_max) if ic_pin_max is not None else None,
        "far_pin_count": ic_pin_far_count,
        "far_rail_count": len(ic_rail_violations),
        "limit_mm": _r4(ic_pin_decap_max_mm),
        "details": ic_rail_worst,
        "violations": ic_rail_violations,
    }
    return bypass_summary, ic_decap_summary


def _compute_display_th_intrusions(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    npth_holes: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Detect non-self through-hole pads falling inside a display mounting-hole envelope."""
    if not npth_holes:
        return []
    holes_by_ref: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    for nh in npth_holes:
        if not isinstance(nh, dict):
            continue
        href = str(nh.get("ref") or "").strip()
        if not href:
            continue
        try:
            holes_by_ref[href].append((float(nh["x"]), float(nh["y"])))
        except (KeyError, TypeError, ValueError):
            continue

    intrusions: list[dict[str, Any]] = []
    for ref in sorted(comps_info.keys()):
        info = comps_info[ref]
        meta = _comp_meta_text(info["comp"])
        if info["zone"] != "HMI_DISPLAY" and not _DISPLAY_META_RE.search(meta):
            continue
        pts = holes_by_ref.get(ref) or []
        if len(pts) < 3:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        minx, maxx = min(xs), max(xs)
        miny, maxy = min(ys), max(ys)
        if (maxx - minx) * (maxy - miny) <= 1.0:
            continue
        env_poly = Polygon([(minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy)])
        for oref in sorted(comps_info.keys()):
            if oref == ref:
                continue
            other = comps_info[oref]
            if other["zone"] == "MOUNTING":
                continue
            hit_pins: list[str] = []
            hit_pts: list[tuple[float, float]] = []
            for p in pads_by_ref.get(oref, []):
                if not p.get("th"):
                    continue
                px, py = float(p["c"][0]), float(p["c"][1])
                if env_poly.contains(Point(px, py)):
                    hit_pins.append(str(p.get("pin") or ""))
                    hit_pts.append((px, py))
            if not hit_pts:
                continue
            cx = sum(pt[0] for pt in hit_pts) / len(hit_pts)
            cy = sum(pt[1] for pt in hit_pts) / len(hit_pts)
            intrusions.append(
                {
                    "display_ref": ref,
                    "display_side": info["side"],
                    "intruder_ref": oref,
                    "intruder_side": other["side"],
                    "pin_count": len(hit_pts),
                    "pins": hit_pins,
                    "envelope_bounds_mm": [_r4(minx), _r4(miny), _r4(maxx), _r4(maxy)],
                    "x": _r4(cx),
                    "y": _r4(cy),
                }
            )
    intrusions.sort(key=lambda r: (r["display_ref"], -r["pin_count"], r["intruder_ref"]))
    return intrusions


def _compute_display_envelopes(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    outline_poly: Polygon | None,
    npth_holes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check bare-glass FPC display fold envelopes and mounting-hole TH intrusions."""
    displays: list[dict[str, Any]] = []
    occlusions: list[dict[str, Any]] = []

    for ref in sorted(comps_info.keys()):
        info = comps_info[ref]
        meta = _comp_meta_text(info["comp"])
        if info["zone"] != "HMI_DISPLAY" and not _DISPLAY_META_RE.search(meta):
            continue
        cpads = pads_by_ref.get(ref, [])
        if len(cpads) < 10:
            continue
        body = info["poly"]
        mrr = body.minimum_rotated_rectangle
        coords = list(mrr.exterior.coords)[:-1] if isinstance(mrr, Polygon) else []
        if len(coords) != 4:
            continue
        e0 = (coords[1][0] - coords[0][0], coords[1][1] - coords[0][1])
        e1 = (coords[2][0] - coords[1][0], coords[2][1] - coords[1][1])
        l0 = math.hypot(e0[0], e0[1])
        l1 = math.hypot(e1[0], e1[1])
        if l0 >= l1:
            long_len, short_len = l0, l1
            ux, uy = e0[0] / max(l0, 1e-9), e0[1] / max(l0, 1e-9)
        else:
            long_len, short_len = l1, l0
            ux, uy = e1[0] / max(l1, 1e-9), e1[1] / max(l1, 1e-9)
        if not (14.0 <= long_len <= 35.0 and short_len <= 5.5 and short_len > 0.1 and (long_len / short_len) >= 3.0):
            continue
        # Canonicalize axis direction for deterministic ±normal labeling
        if ux < -1e-6 or (abs(ux) <= 1e-6 and uy < 0.0):
            ux, uy = -ux, -uy
        nx, ny = -uy, ux

        exp_sz = info["comp"].get("display_size_mm")
        if isinstance(exp_sz, (list, tuple)) and len(exp_sz) >= 2:
            try:
                glass_w = max(float(exp_sz[0]), long_len)
                glass_h = max(float(exp_sz[1]), 5.0)
            except (TypeError, ValueError):
                glass_w, glass_h = max(27.3, long_len + 1.0), 19.26
        else:
            glass_w, glass_h = max(27.3, long_len + 1.0), 19.26

        bcoords = list(body.exterior.coords) if isinstance(body, Polygon) else coords
        us = [px * ux + py * uy for px, py in bcoords]
        ns = [px * nx + py * ny for px, py in bcoords]
        u_mid = 0.5 * (min(us) + max(us))
        n_min, n_max = min(ns), max(ns)

        def _rect_un(u0: float, u1: float, n0: float, n1: float) -> Polygon:
            return Polygon([
                (u0 * ux + n0 * nx, u0 * uy + n0 * ny),
                (u1 * ux + n0 * nx, u1 * uy + n0 * ny),
                (u1 * ux + n1 * nx, u1 * uy + n1 * ny),
                (u0 * ux + n1 * nx, u0 * uy + n1 * ny),
            ])

        dir_results: list[dict[str, Any]] = []
        for label, poly in (
            ("pos_normal", _rect_un(u_mid - 0.5 * glass_w, u_mid + 0.5 * glass_w, n_max, n_max + glass_h)),
            ("neg_normal", _rect_un(u_mid - 0.5 * glass_w, u_mid + 0.5 * glass_w, n_min - glass_h, n_min)),
        ):
            overhang_mm = 0.0
            if outline_poly is not None:
                outside = poly.difference(outline_poly)
                if not outside.is_empty and float(outside.area) > 1e-3:
                    out_pts = _iter_geom_coords(outside)
                    if out_pts:
                        overhang_mm = max(float(outline_poly.distance(Point(px, py))) for px, py in out_pts)
            blockers: list[str] = []
            for oref in sorted(comps_info.keys()):
                if oref == ref:
                    continue
                other = comps_info[oref]
                if other["side"] != info["side"] or other["zone"] == "MOUNTING":
                    continue
                opads = pads_by_ref.get(oref, [])
                has_th = any(bool(p.get("th")) or float(p.get("hole", 0.0) or 0.0) > 1e-6 for p in opads)
                height_raw = other["comp"].get("height_mm")
                try:
                    is_tall = height_raw is not None and float(height_raw) >= 3.0
                except (TypeError, ValueError):
                    is_tall = False
                is_blocker = (
                    _is_tactile_switch(oref, other["comp"])
                    or _is_rotary_encoder(oref, other["comp"], float(other["poly"].area))
                    or (other["zone"] == "CONNECTOR" and has_th)
                    or is_tall
                )
                if not is_blocker:
                    continue
                if poly.intersects(other["poly"]):
                    inter = poly.intersection(other["poly"])
                    if not inter.is_empty and float(inter.area) > 0.05:
                        blockers.append(oref)
            valid = (overhang_mm <= 0.5) and (len(blockers) == 0)
            dir_results.append(
                {
                    "direction": label,
                    "overhang_mm": _r4(overhang_mm),
                    "blockers": blockers,
                    "valid": valid,
                }
            )

        any_valid = any(d["valid"] for d in dir_results)
        rec = {
            "ref": ref,
            "side": info["side"],
            "fpc_size_mm": [_r4(long_len), _r4(short_len)],
            "glass_envelope_mm": [_r4(glass_w), _r4(glass_h)],
            "directions": dir_results,
            "valid": any_valid,
            "x": _r4(info["cx"]),
            "y": _r4(info["cy"]),
        }
        displays.append(rec)
        if not any_valid:
            occlusions.append(rec)

    th_intrusions = _compute_display_th_intrusions(comps_info, pads_by_ref, npth_holes)
    return {
        "display_count": len(displays),
        "occlusion_count": len(occlusions),
        "displays": displays,
        "occlusions": occlusions,
        "th_intrusion_count": len(th_intrusions),
        "th_intrusions": th_intrusions,
    }


def _compute_rotary_encoders(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    *,
    knob_collision_mm: float = 20.0,
    knob_tight_mm: float = 24.0,
    rc_max_mm: float = 12.0,
) -> dict[str, Any]:
    """Audit pairwise rotary encoder/potentiometer knob pitch and local RC clustering."""
    encoders = [
        comps_info[r]
        for r in sorted(comps_info.keys())
        if _is_rotary_encoder(r, comps_info[r]["comp"], float(comps_info[r]["poly"].area))
    ]
    pitch_collisions: list[dict[str, Any]] = []
    pitch_tight: list[dict[str, Any]] = []
    for i in range(len(encoders)):
        a = encoders[i]
        for j in range(i + 1, len(encoders)):
            b = encoders[j]
            if a["side"] != b["side"]:
                continue
            pitch = math.hypot(a["cx"] - b["cx"], a["cy"] - b["cy"])
            rec = {
                "ref_a": a["ref"],
                "ref_b": b["ref"],
                "side": a["side"],
                "pitch_mm": _r4(pitch),
                "x": _r4(0.5 * (a["cx"] + b["cx"])),
                "y": _r4(0.5 * (a["cy"] + b["cy"])),
            }
            if pitch < float(knob_collision_mm) - 1e-6:
                pitch_collisions.append(rec)
            elif pitch < float(knob_tight_mm) - 1e-6:
                pitch_tight.append(rec)

    # Local RC pull-up/debounce passives wired directly to each encoder's signal net
    rc_far: list[dict[str, Any]] = []
    rc_checked = 0
    net_to_passives: dict[str, list[tuple[str, float, float, str]]] = collections.defaultdict(list)
    for ref in sorted(comps_info.keys()):
        if not re.match(r"^(?:R|C)(?:\d|_|$)", ref, re.IGNORECASE):
            continue
        cpads = pads_by_ref.get(ref, [])
        if len(cpads) != 2:
            continue
        nets = [str(p.get("net") or "").strip() for p in cpads]
        if not all(nets) or len(set(nets)) != 2:
            continue
        pwr_gnd = [i for i, n in enumerate(nets) if is_power_or_gnd_net(n)]
        if len(pwr_gnd) != 1:
            continue
        sig_idx = 1 - pwr_gnd[0]
        sig_net = nets[sig_idx]
        if _NC_NET_RE.match(sig_net):
            continue
        net_to_passives[sig_net].append((ref, float(cpads[sig_idx]["c"][0]), float(cpads[sig_idx]["c"][1]), comps_info[ref]["side"]))

    for enc in encoders:
        eref = enc["ref"]
        epads = pads_by_ref.get(eref, [])
        sig_pads_by_net: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
        for p in epads:
            net = str(p.get("net") or "").strip()
            if not net or _NC_NET_RE.match(net) or is_power_or_gnd_net(net):
                continue
            sig_pads_by_net[net].append((float(p["c"][0]), float(p["c"][1])))
        for net in sorted(sig_pads_by_net.keys()):
            epts = sig_pads_by_net[net]
            for pref, px, py, pside in net_to_passives.get(net, []):
                # Distance to encoder's matching signal pad (fall back to closest encoder pad)
                dist = min(math.hypot(px - ex, py - ey) for ex, ey in epts)
                rc_checked += 1
                if dist > float(rc_max_mm) + 1e-6:
                    rc_far.append(
                        {
                            "encoder_ref": eref,
                            "passive_ref": pref,
                            "net": net,
                            "side": pside,
                            "dist_mm": _r4(dist),
                            "limit_mm": _r4(rc_max_mm),
                            "x": _r4(px),
                            "y": _r4(py),
                        }
                    )
    rc_far.sort(key=lambda r: (-r["dist_mm"], r["encoder_ref"], r["passive_ref"]))
    return {
        "encoder_count": len(encoders),
        "encoder_refs": [e["ref"] for e in encoders],
        "pitch_collision_count": len(pitch_collisions),
        "pitch_tight_count": len(pitch_tight),
        "pitch_collisions": pitch_collisions,
        "pitch_tight": pitch_tight,
        "rc_checked": rc_checked,
        "rc_far_count": len(rc_far),
        "rc_far": rc_far,
    }


def _outward_normal_on_poly(outline_poly: Polygon, cx: float, cy: float) -> tuple[tuple[float, float], str]:
    """Return outward unit normal and nearest cardinal edge label on ``outline_poly.exterior``."""
    coords = list(outline_poly.exterior.coords)
    best_n = (0.0, 0.0)
    best_d = float("inf")
    for i in range(len(coords) - 1):
        x1, y1 = float(coords[i][0]), float(coords[i][1])
        x2, y2 = float(coords[i + 1][0]), float(coords[i + 1][1])
        dx, dy = x2 - x1, y2 - y1
        seg_l = math.hypot(dx, dy)
        if seg_l < 1e-9:
            continue
        t = max(0.0, min(1.0, ((cx - x1) * dx + (cy - y1) * dy) / (seg_l * seg_l)))
        px, py = x1 + t * dx, y1 + t * dy
        dist = math.hypot(cx - px, cy - py)
        if dist < best_d:
            best_d = dist
            nx, ny = -dy / seg_l, dx / seg_l
            mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
            eps = min(0.05, max(0.001, seg_l * 0.1))
            if outline_poly.contains(Point(mx + nx * eps, my + ny * eps)):
                nx, ny = -nx, -ny
            best_n = (nx, ny)
    if best_n == (0.0, 0.0):
        bminx, bminy, bmaxx, bmaxy = outline_poly.bounds
        gaps = {"W": abs(cx - bminx), "E": abs(bmaxx - cx), "S": abs(cy - bminy), "N": abs(bmaxy - cy)}
        edge = min(gaps, key=lambda k: gaps[k])
        return {"W": (-1.0, 0.0), "E": (1.0, 0.0), "S": (0.0, -1.0), "N": (0.0, 1.0)}[edge], edge
    cardinal = {
        "W": -best_n[0],
        "E": best_n[0],
        "S": -best_n[1],
        "N": best_n[1],
    }
    return best_n, max(cardinal, key=lambda k: cardinal[k])


def _infer_pad_asymmetry_vec(cpads: list[dict[str, Any]]) -> tuple[float, float] | None:
    """Infer signed mating axis from larger shell/anchor pads vs smaller signal pads."""
    if len(cpads) < 3:
        return None
    areas: list[float] = []
    for p in cpads:
        g = p.get("g")
        if g is None or g.is_empty:
            return None
        areas.append(float(g.area))
    amin = min(areas)
    if amin <= 1e-6 or max(areas) < 1.5 * amin:
        return None
    big = [(float(p["c"][0]), float(p["c"][1])) for p, a in zip(cpads, areas) if a >= 1.5 * amin]
    sml = [(float(p["c"][0]), float(p["c"][1])) for p, a in zip(cpads, areas) if a < 1.5 * amin]
    if not big or not sml:
        return None
    bx = sum(x for x, _ in big) / len(big) - sum(x for x, _ in sml) / len(sml)
    by = sum(y for _, y in big) / len(big) - sum(y for _, y in sml) / len(sml)
    bl = math.hypot(bx, by)
    if bl < 0.5:
        return None
    return (bx / bl, by / bl)


def _pad_pca_axis(cpads: list[dict[str, Any]]) -> tuple[float, float, tuple[float, float] | None]:
    """Return ``(eig_major, eig_minor, major_unit_vec)`` for distinct pad centers."""
    pts: list[tuple[float, float]] = []
    seen: set[tuple[int, int]] = set()
    for p in cpads:
        x, y = float(p["c"][0]), float(p["c"][1])
        key = (int(round(x * 1000.0)), int(round(y * 1000.0)))
        if key not in seen:
            seen.add(key)
            pts.append((x, y))
    if len(pts) < 2:
        return 0.0, 0.0, None
    mx = sum(x for x, _ in pts) / len(pts)
    my = sum(y for _, y in pts) / len(pts)
    cxx = sum((x - mx) ** 2 for x, _ in pts) / len(pts)
    cyy = sum((y - my) ** 2 for _, y in pts) / len(pts)
    cxy = sum((x - mx) * (y - my) for x, y in pts) / len(pts)
    tr = cxx + cyy
    det = cxx * cyy - cxy * cxy
    disc = max(0.0, tr * tr * 0.25 - det)
    l1 = tr * 0.5 + math.sqrt(disc)
    l2 = max(0.0, tr * 0.5 - math.sqrt(disc))
    if abs(cxy) > 1e-9:
        vx, vy = l1 - cyy, cxy
    elif cxx >= cyy:
        vx, vy = 1.0, 0.0
    else:
        vx, vy = 0.0, 1.0
    vl = math.hypot(vx, vy)
    return l1, l2, (vx / vl, vy / vl) if vl > 1e-9 else None


def _resolve_connector_launch_vec(
    conn: dict[str, Any],
    cpads: list[dict[str, Any]],
    body_db: dict[str, list[Any]] | None,
    placements: dict[str, Any],
    *,
    allow_unsigned_row: bool = False,
) -> tuple[tuple[float, float] | None, str, bool]:
    """Return ``(unit_vec, source, is_signed)`` for a connector mating/launch axis."""
    ref = conn["ref"]
    comp = conn["comp"]
    cx, cy = float(conn["cx"]), float(conn["cy"])
    ov = placements.get(ref)

    # 1. Explicit launch vector
    lv = comp.get("launch_vec")
    if isinstance(lv, (list, tuple)) and len(lv) >= 2:
        try:
            pts_w = transform_local_points(comp, [(0.0, 0.0), (float(lv[0]), float(lv[1]))], placement=ov)
            vx, vy = pts_w[1][0] - pts_w[0][0], pts_w[1][1] - pts_w[0][1]
            vl = math.hypot(vx, vy)
            if vl > 1e-4:
                return (vx / vl, vy / vl), "explicit_launch_vec", True
        except (TypeError, ValueError):
            pass

    # 2. EasyEDA 3D Model Transform horizontal offset (fields 6,7 in mil)
    params = comp.get("params")
    if isinstance(params, dict):
        tf = params.get("3D Model Transform") or params.get("3d_model_transform")
        if isinstance(tf, str) and "," in tf:
            toks = [t.strip() for t in tf.split(",")]
            if len(toks) >= 8:
                try:
                    tx_mil = float(toks[6])
                    ty_mil = float(toks[7])
                    if math.hypot(tx_mil, ty_mil) >= 50.0:
                        dx_mm = tx_mil * 0.0254
                        dy_mm = ty_mil * 0.0254
                        loc_pt = (-dx_mm, -dy_mm) if conn["side"] == "BOT" else (dx_mm, dy_mm)
                        pts_w = transform_local_points(comp, [(0.0, 0.0), loc_pt], placement=ov)
                        vx, vy = pts_w[1][0] - pts_w[0][0], pts_w[1][1] - pts_w[0][1]
                        vl = math.hypot(vx, vy)
                        if vl > 1e-4:
                            return (vx / vl, vy / vl), "3d_model_transform", True
                except (TypeError, ValueError):
                    pass

    # 3. body_db 3D footprint centroid offset relative to 2D body center
    if body_db:
        pkg = str(comp.get("pkg") or "")
        if pkg and pkg in body_db:
            p3s: list[Polygon] = []
            for raw_entry in body_db.get(pkg) or []:
                norm = _normalize_body_entry(raw_entry)
                if norm is None:
                    continue
                pts = transform_body_to_board(comp, norm["pts"], placement=ov)
                try:
                    p3 = Polygon(pts)
                    if not p3.is_valid:
                        p3 = p3.buffer(0)
                    if not p3.is_empty and float(p3.area) > 1e-6:
                        p3s.append(p3)
                except Exception:
                    continue
            if p3s:
                c3 = unary_union(p3s).centroid
                vx, vy = float(c3.x) - cx, float(c3.y) - cy
                vl = math.hypot(vx, vy)
                if vl >= 1.0:
                    return (vx / vl, vy / vl), "body_3d_centroid", True

    # 4. Geometry-based shell/anchor pad vs signal-pin asymmetry fallback
    asym_vec = _infer_pad_asymmetry_vec(cpads)
    if asym_vec is not None:
        return asym_vec, "pad_asymmetry", True

    # 5. Unsigned collinear pad-row normal fallback (catches 90-degree sideways mounting)
    if allow_unsigned_row:
        eig_major, eig_minor, major_u = _pad_pca_axis(cpads)
        if major_u is not None and eig_major >= 1.5 and (eig_minor / eig_major) < 0.05:
            return (-major_u[1], major_u[0]), "pad_row_axis_unsigned", False

    return None, "unknown", False


def _compute_rf_connectors(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    outline_poly: Polygon | None,
    body_db: dict[str, list[Any]] | None,
    placements: dict[str, Any],
    *,
    min_co_edge_pitch_mm: float = 10.0,
    min_outward_dot: float = 0.7,
    edge_check_dist_mm: float = 3.0,
) -> dict[str, Any]:
    """Audit edge-launch RF/coaxial connectors for co-edge wrench pitch, outward orientation, and unknown orientation."""
    rf_conns = [
        comps_info[r]
        for r in sorted(comps_info.keys())
        if _is_rf_coax_connector(r, comps_info[r]["comp"])
    ]
    pitch_tight: list[dict[str, Any]] = []
    inward_violations: list[dict[str, Any]] = []
    unknown_orientations: list[dict[str, Any]] = []
    details: list[dict[str, Any]] = []

    if not rf_conns or outline_poly is None:
        return {
            "connector_count": len(rf_conns),
            "pitch_tight_count": 0,
            "inward_count": 0,
            "unknown_orientation_count": 0,
            "min_outward_dot": _r4(min_outward_dot),
            "details": [],
            "pitch_tight": [],
            "inward_violations": [],
            "unknown_orientations": [],
        }

    by_edge: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for conn in rf_conns:
        ref = conn["ref"]
        comp = conn["comp"]
        cx, cy = float(conn["cx"]), float(conn["cy"])
        (out_nx, out_ny), nearest_edge = _outward_normal_on_poly(outline_poly, cx, cy)
        edge_dist = float(conn["poly"].distance(outline_poly.exterior))
        if edge_dist <= 8.0:
            by_edge[(conn["side"], nearest_edge)].append(conn)

        params = comp.get("params") if isinstance(comp.get("params"), dict) else {}
        meta_ext = f"{_comp_meta_text(comp)} {params.get('3D Model Title') or ''}"
        is_vertical_micro = bool(_VERTICAL_MICRO_COAX_RE.search(meta_ext))
        if is_vertical_micro and not comp.get("launch_vec"):
            details.append(
                {
                    "ref": ref,
                    "side": conn["side"],
                    "nearest_edge": nearest_edge,
                    "edge_dist_mm": _r4(edge_dist),
                    "orientation_source": "vertical_micro_coax_exempt",
                    "outward_dot": None,
                    "inward": False,
                    "orientation_unknown": False,
                }
            )
            continue

        bvec, ori_src, is_signed = _resolve_connector_launch_vec(
            conn,
            pads_by_ref.get(ref, []),
            body_db,
            placements,
            allow_unsigned_row=True,
        )

        outward_dot: float | None = None
        inward = False
        unknown_ori = False
        if bvec is not None:
            raw_dot = bvec[0] * out_nx + bvec[1] * out_ny
            if is_signed:
                outward_dot = raw_dot
                if outward_dot < float(min_outward_dot) - 1e-6:
                    inward = True
                    inward_violations.append(
                        {
                            "ref": ref,
                            "side": conn["side"],
                            "nearest_edge": nearest_edge,
                            "orientation_source": ori_src,
                            "outward_dot": _r4(outward_dot),
                            "min_required_dot": _r4(min_outward_dot),
                            "sideways_detected": False,
                            "launch_vec": [_r4(bvec[0]), _r4(bvec[1])],
                            "x": _r4(cx),
                            "y": _r4(cy),
                        }
                    )
            else:
                unsigned_dot = abs(raw_dot)
                if unsigned_dot < float(min_outward_dot) - 1e-6:
                    outward_dot = unsigned_dot
                    inward = True
                    inward_violations.append(
                        {
                            "ref": ref,
                            "side": conn["side"],
                            "nearest_edge": nearest_edge,
                            "orientation_source": ori_src,
                            "outward_dot": _r4(unsigned_dot),
                            "min_required_dot": _r4(min_outward_dot),
                            "sideways_detected": True,
                            "launch_vec": [_r4(bvec[0]), _r4(bvec[1])],
                            "x": _r4(cx),
                            "y": _r4(cy),
                        }
                    )
                elif edge_dist <= float(edge_check_dist_mm) and not is_vertical_micro:
                    unknown_ori = True
                    unknown_orientations.append(
                        {
                            "ref": ref,
                            "side": conn["side"],
                            "nearest_edge": nearest_edge,
                            "edge_dist_mm": _r4(edge_dist),
                            "orientation_source": ori_src,
                            "reason": "unsigned_axis_aligned_sign_ambiguous",
                            "x": _r4(cx),
                            "y": _r4(cy),
                        }
                    )
        elif edge_dist <= float(edge_check_dist_mm) and not is_vertical_micro:
            unknown_ori = True
            unknown_orientations.append(
                {
                    "ref": ref,
                    "side": conn["side"],
                    "nearest_edge": nearest_edge,
                    "edge_dist_mm": _r4(edge_dist),
                    "orientation_source": ori_src,
                    "reason": "no_launch_vector_metadata",
                    "x": _r4(cx),
                    "y": _r4(cy),
                }
            )

        details.append(
            {
                "ref": ref,
                "side": conn["side"],
                "nearest_edge": nearest_edge,
                "edge_dist_mm": _r4(edge_dist),
                "orientation_source": ori_src,
                "outward_dot": _r4(outward_dot) if outward_dot is not None else None,
                "inward": inward,
                "orientation_unknown": unknown_ori,
            }
        )

    for (_side, edge), items in sorted(by_edge.items()):
        if len(items) < 2:
            continue
        coord_idx = 1 if edge in ("W", "E") else 0
        ordered = sorted(items, key=lambda it: (it["cy"] if coord_idx == 1 else it["cx"], it["ref"]))
        for i in range(len(ordered) - 1):
            a, b = ordered[i], ordered[i + 1]
            pitch = math.hypot(a["cx"] - b["cx"], a["cy"] - b["cy"])
            if pitch < float(min_co_edge_pitch_mm) - 1e-6:
                pitch_tight.append(
                    {
                        "ref_a": min(a["ref"], b["ref"]),
                        "ref_b": max(a["ref"], b["ref"]),
                        "edge": edge,
                        "side": a["side"],
                        "pitch_mm": _r4(pitch),
                        "min_required_mm": _r4(min_co_edge_pitch_mm),
                        "x": _r4(0.5 * (a["cx"] + b["cx"])),
                        "y": _r4(0.5 * (a["cy"] + b["cy"])),
                    }
                )

    return {
        "connector_count": len(rf_conns),
        "pitch_tight_count": len(pitch_tight),
        "inward_count": len(inward_violations),
        "unknown_orientation_count": len(unknown_orientations),
        "min_outward_dot": _r4(min_outward_dot),
        "details": details,
        "pitch_tight": pitch_tight,
        "inward_violations": inward_violations,
        "unknown_orientations": unknown_orientations,
    }


def _compute_edge_connectors_orientation(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    outline_poly: Polygon | None,
    body_db: dict[str, list[Any]] | None,
    placements: dict[str, Any],
    *,
    min_outward_dot: float = 0.7,
    edge_check_dist_mm: float = 3.0,
) -> dict[str, Any]:
    """Audit non-RF side-entry board-edge connectors whose mating axis is inferable."""
    checked: list[dict[str, Any]] = []
    misoriented: list[dict[str, Any]] = []
    if outline_poly is None:
        return {
            "checked_count": 0,
            "misoriented_count": 0,
            "min_outward_dot": _r4(min_outward_dot),
            "details": [],
            "misoriented": [],
        }

    for ref in sorted(comps_info.keys()):
        conn = comps_info[ref]
        if _is_rf_coax_connector(ref, conn["comp"]):
            continue
        pkg = str(conn["comp"].get("pkg") or "")
        meta = _comp_meta_text(conn["comp"])
        if not (_SIDE_ENTRY_CONN_RE.search(pkg) or _SIDE_ENTRY_CONN_RE.search(meta)):
            continue
        edge_dist = float(conn["poly"].distance(outline_poly.exterior))
        if edge_dist > float(edge_check_dist_mm):
            continue
        bvec, ori_src, is_signed = _resolve_connector_launch_vec(
            conn,
            pads_by_ref.get(ref, []),
            body_db,
            placements,
            allow_unsigned_row=False,
        )
        if bvec is None or not is_signed:
            continue
        cx, cy = float(conn["cx"]), float(conn["cy"])
        (out_nx, out_ny), nearest_edge = _outward_normal_on_poly(outline_poly, cx, cy)
        outward_dot = bvec[0] * out_nx + bvec[1] * out_ny
        bad = outward_dot < float(min_outward_dot) - 1e-6
        rec = {
            "ref": ref,
            "side": conn["side"],
            "nearest_edge": nearest_edge,
            "edge_dist_mm": _r4(edge_dist),
            "orientation_source": ori_src,
            "outward_dot": _r4(outward_dot),
            "min_required_dot": _r4(min_outward_dot),
            "misoriented": bad,
            "x": _r4(cx),
            "y": _r4(cy),
        }
        checked.append(rec)
        if bad:
            misoriented.append(rec)

    return {
        "checked_count": len(checked),
        "misoriented_count": len(misoriented),
        "min_outward_dot": _r4(min_outward_dot),
        "details": checked,
        "misoriented": misoriented,
    }


def _compute_pre_freeze_fab_clearance(
    board_norm: dict[str, Any],
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    all_pads: list[dict[str, Any]],
    outline_poly: Polygon | None,
    *,
    pad_edge_high_mm: float = 0.20,
    pad_edge_med_mm: float = 0.25,
    default_mask_exp_mm: float = 0.05,
    mh_mask_high_mm: float = 0.10,
    mh_mask_med_mm: float = 0.20,
    mounting_drill_min_mm: float = 1.8,
) -> dict[str, Any]:
    """Phase 1 pre-freeze DFM checks: pad-to-outline clearance and mounting-hole solder-mask clearance."""
    pad_edge_viols: list[dict[str, Any]] = []
    if outline_poly is not None:
        bnd = outline_poly.boundary
        for ref in sorted(comps_info.keys()):
            info = comps_info[ref]
            if info["zone"] == "MOUNTING":
                continue
            comp = info["comp"]
            pkg = str(comp.get("pkg") or "")
            cpads = pads_by_ref.get(ref, [])
            is_edge_tab_comp = bool(_EDGE_TAB_PKG_RE.search(pkg) or _EDGE_TAB_REF_RE.match(ref))
            is_single_pad_tab = len(cpads) == 1 and bool(_SINGLE_PAD_EDGE_PKG_RE.search(pkg))
            for p in cpads:
                pg = p.get("g")
                if pg is None or pg.is_empty:
                    continue
                straddles = bool(pg.intersects(bnd) or not outline_poly.contains(Point(p["c"])))
                dist = 0.0 if straddles else float(pg.distance(bnd))
                # Exempt intentional edge-straddling / castellated / card-edge / single-pad edge fingers
                if dist <= 0.01:
                    continue
                if is_single_pad_tab and dist <= 0.05:
                    continue
                if is_edge_tab_comp and dist <= 0.15:
                    continue
                if dist < float(pad_edge_high_mm) - 1e-6:
                    sev = "high"
                elif dist < float(pad_edge_med_mm) - 1e-6:
                    sev = "medium"
                else:
                    continue
                pad_edge_viols.append(
                    {
                        "severity": sev,
                        "pad_id": str(p.get("id") or f"{ref}.{p.get('pin', '')}"),
                        "ref": ref,
                        "pin": str(p.get("pin") or ""),
                        "net": str(p.get("net") or ""),
                        "side": info["side"],
                        "dist_mm": _r4(dist),
                        "required_mm": _r4(pad_edge_high_mm if sev == "high" else pad_edge_med_mm),
                        "x": _r4(float(p["c"][0])),
                        "y": _r4(float(p["c"][1])),
                    }
                )
    pad_edge_viols.sort(key=lambda r: (0 if r["severity"] == "high" else 1, r["dist_mm"], r["pad_id"]))

    # Index raw per-pad solder-mask expansion if provided
    raw_mask_exp: dict[tuple[str, str, int], float] = {}
    for rref, rcomp in _board_comps(board_norm).items():
        if not isinstance(rcomp, dict):
            continue
        for pidx, rpad in enumerate(rcomp.get("pads") or []):
            if isinstance(rpad, dict) and rpad.get("mask_exp") is not None:
                try:
                    raw_mask_exp[(str(rref), str(rpad.get("pin") or ""), pidx)] = float(rpad["mask_exp"])
                except (TypeError, ValueError):
                    pass

    def _mask_exp(p: dict[str, Any]) -> float:
        if "mask_exp" in p and p["mask_exp"] is not None:
            try:
                return float(p["mask_exp"])
            except (TypeError, ValueError):
                pass
        rref = str(p.get("ref") or "")
        rpin = str(p.get("pin") or "")
        for (kr, kp, _ki), val in raw_mask_exp.items():
            if kr == rref and kp == rpin:
                return val
        return float(default_mask_exp_mm)

    mh_pads: list[dict[str, Any]] = []
    for p in all_pads:
        hole = float(p.get("hole", 0.0) or 0.0)
        if bool(p.get("th")) and hole >= float(mounting_drill_min_mm) - 1e-6:
            mh_pads.append(p)

    mh_mask_viols: list[dict[str, Any]] = []
    if mh_pads:
        for ref in sorted(comps_info.keys()):
            if ref.startswith("_"):
                continue
            info = comps_info[ref]
            if info["zone"] == "MOUNTING":
                continue
            for p in pads_by_ref.get(ref, []):
                pg = p.get("g")
                if pg is None or pg.is_empty:
                    continue
                p_layers = {str(l) for l in (p.get("layers") or [])} & {"TOP", "BOT"}
                if not p_layers:
                    continue
                p_net = str(p.get("net") or "").strip()
                exp_p = _mask_exp(p)
                for mp in mh_pads:
                    if str(mp.get("ref") or "") == ref:
                        continue
                    m_layers = {str(l) for l in (mp.get("layers") or [])} & {"TOP", "BOT"}
                    shared = p_layers & m_layers
                    if not shared:
                        continue
                    m_net = str(mp.get("net") or "").strip()
                    if p_net and m_net and p_net == m_net:
                        continue
                    cu_gap = float(pg.distance(mp["g"]))
                    edge_gap = cu_gap - (exp_p + _mask_exp(mp))
                    if edge_gap < float(mh_mask_high_mm) - 1e-6:
                        sev = "high"
                    elif edge_gap < float(mh_mask_med_mm) - 1e-6:
                        sev = "medium"
                    else:
                        continue
                    layer_lbl = sorted(shared)[0]
                    mh_mask_viols.append(
                        {
                            "severity": sev,
                            "pad_id": str(p.get("id") or f"{ref}.{p.get('pin', '')}"),
                            "mounting_pad_id": str(mp.get("id") or f"{mp.get('ref', '')}.{mp.get('pin', '')}"),
                            "ref": ref,
                            "net": p_net,
                            "mounting_net": m_net,
                            "layer": layer_lbl,
                            "copper_gap_mm": _r4(cu_gap),
                            "mask_edge_gap_mm": _r4(edge_gap),
                            "required_mm": _r4(mh_mask_high_mm if sev == "high" else mh_mask_med_mm),
                            "x": _r4(0.5 * (float(p["c"][0]) + float(mp["c"][0]))),
                            "y": _r4(0.5 * (float(p["c"][1]) + float(mp["c"][1]))),
                        }
                    )
    mh_mask_viols.sort(key=lambda r: (0 if r["severity"] == "high" else 1, r["mask_edge_gap_mm"], r["pad_id"]))

    pe_high = sum(1 for v in pad_edge_viols if v["severity"] == "high")
    pe_med = len(pad_edge_viols) - pe_high
    mh_high = sum(1 for v in mh_mask_viols if v["severity"] == "high")
    mh_med = len(mh_mask_viols) - mh_high
    high_total = pe_high + mh_high
    med_total = pe_med + mh_med
    return {
        "passed": high_total == 0,
        "high_count": high_total,
        "medium_count": med_total,
        "pad_edge_high_count": pe_high,
        "pad_edge_medium_count": pe_med,
        "pad_edge_violations": pad_edge_viols,
        "mounting_mask_high_count": mh_high,
        "mounting_mask_medium_count": mh_med,
        "mounting_mask_violations": mh_mask_viols,
        "thresholds": {
            "pad_edge_high_mm": _r4(pad_edge_high_mm),
            "pad_edge_med_mm": _r4(pad_edge_med_mm),
            "mask_exp_default_mm": _r4(default_mask_exp_mm),
            "mh_mask_high_mm": _r4(mh_mask_high_mm),
            "mh_mask_med_mm": _r4(mh_mask_med_mm),
            "mounting_drill_min_mm": _r4(mounting_drill_min_mm),
        },
    }


def _compute_escape_congestion(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    mst_edges: list[dict[str, Any]],
    outline_poly: Polygon | None,
    *,
    min_pads: int = 16,
    max_pitch_mm: float = 0.80,
    neighbor_margin_mm: float = 0.60,
    probe_depth_mm: float = 1.50,
) -> dict[str, Any]:
    """Evaluate free escape corridor margins and local ratsnest crossing density around fine-pitch ICs."""
    details: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    mst_lines = [LineString([e["a"], e["b"]]) for e in mst_edges]

    for ref in sorted(comps_info.keys()):
        info = comps_info[ref]
        if info["zone"] in ("CONNECTOR", "HMI_DISPLAY", "MOUNTING"):
            continue
        cpads = pads_by_ref.get(ref, [])
        if len(cpads) < int(min_pads):
            continue
        distinct_pts = sorted({(round(float(p["c"][0]), 3), round(float(p["c"][1]), 3)) for p in cpads})
        if len(distinct_pts) < int(min_pads):
            continue
        min_pitch = float("inf")
        for i in range(len(distinct_pts)):
            xi, yi = distinct_pts[i]
            for j in range(i + 1, len(distinct_pts)):
                d = math.hypot(xi - distinct_pts[j][0], yi - distinct_pts[j][1])
                if 0.05 < d < min_pitch:
                    min_pitch = d
        if not math.isfinite(min_pitch) or min_pitch > float(max_pitch_mm) + 1e-6:
            continue

        body = info["poly"]
        side = info["side"]
        if "vrot" in info:
            vrot = float(info["vrot"]) % 360.0
            rot_deg = float(info.get("rot", vrot)) % 360.0
        else:
            _cx_p, _cy_p, rot_deg, _mir_p, vrot = resolve_comp_pose(info["comp"])
        rot_mod = vrot % 90.0
        is_rotated = (rot_mod > 1e-3) and (rot_mod < 90.0 - 1e-3)
        if is_rotated:
            origin = (float(info["cx"]), float(info["cy"]))
            local_body = rotate(body, -vrot, origin=origin, use_radians=False)
            lx0, ly0, lx1, ly1 = local_body.bounds
            probes = {
                "W": rotate(box(lx0 - probe_depth_mm, ly0, lx0, ly1), vrot, origin=origin, use_radians=False),
                "E": rotate(box(lx1, ly0, lx1 + probe_depth_mm, ly1), vrot, origin=origin, use_radians=False),
                "S": rotate(box(lx0, ly0 - probe_depth_mm, lx1, ly0), vrot, origin=origin, use_radians=False),
                "N": rotate(box(lx0, ly1, lx1, ly1 + probe_depth_mm), vrot, origin=origin, use_radians=False),
            }
        else:
            bx0, by0, bx1, by1 = body.bounds
            probes = {
                "W": box(bx0 - probe_depth_mm, by0, bx0, by1),
                "E": box(bx1, by0, bx1 + probe_depth_mm, by1),
                "S": box(bx0, by0 - probe_depth_mm, bx1, by0),
                "N": box(bx0, by1, bx1, by1 + probe_depth_mm),
            }
        side_min_gap: dict[str, float] = {k: float(probe_depth_mm) for k in ("N", "S", "E", "W")}
        for oref, other in comps_info.items():
            if oref == ref or other["side"] != side or other["zone"] == "MOUNTING":
                continue
            opoly = other["poly"]
            for sname, pbox in probes.items():
                if not opoly.intersects(pbox):
                    continue
                inter = opoly.intersection(pbox)
                if inter.is_empty:
                    continue
                d_edge = float(body.distance(inter))
                if d_edge < side_min_gap[sname]:
                    side_min_gap[sname] = d_edge

        if outline_poly is not None:
            ext = outline_poly.exterior
            for sname, pbox in probes.items():
                if ext.intersects(pbox):
                    edge_seg = ext.intersection(pbox)
                    if not edge_seg.is_empty:
                        d_b = float(body.distance(edge_seg))
                        if d_b < side_min_gap[sname]:
                            side_min_gap[sname] = d_b

        crowded_labels = [s for s in ("N", "S", "E", "W") if side_min_gap[s] < float(neighbor_margin_mm) - 1e-6]
        free_margin_min = min(side_min_gap.values())

        halo = body.buffer(2.0)
        local_idxs = [idx for idx, ls in enumerate(mst_lines) if ls.intersects(halo)]
        local_nets = {mst_edges[idx]["net"] for idx in local_idxs}
        local_crossings = 0
        if len(local_idxs) >= 2:
            sub_lines = [mst_lines[idx] for idx in local_idxs]
            sub_nets = [mst_edges[idx]["net"] for idx in local_idxs]
            sub_tree = STRtree(sub_lines)
            for li in range(len(sub_lines)):
                for ri_raw in sub_tree.query(sub_lines[li], predicate="crosses"):
                    ri = int(ri_raw)
                    if ri > li and sub_nets[li] != sub_nets[ri]:
                        local_crossings += 1
        cross_density = local_crossings / max(1, len(local_nets))
        congested = (len(crowded_labels) >= 3) or (
            len(crowded_labels) >= 2 and local_crossings >= 30 and cross_density >= 3.0
        )

        rec = {
            "ref": ref,
            "side": side,
            "pad_count": len(cpads),
            "min_pitch_mm": _r4(min_pitch),
            "crowded_sides": len(crowded_labels),
            "crowded_side_labels": crowded_labels,
            "side_min_gap_mm": {k: _r4(v) for k, v in side_min_gap.items()},
            "free_margin_min_mm": _r4(free_margin_min),
            "local_ratsnest_crossings": local_crossings,
            "local_nets_count": len(local_nets),
            "local_crossing_density": _r4(cross_density),
            "congested": congested,
            "probe_frame": "rotated" if is_rotated else "axis_aligned",
            "rot_deg": _r4(rot_deg),
            "x": _r4(info["cx"]),
            "y": _r4(info["cy"]),
        }
        details.append(rec)
        if congested:
            violations.append(rec)

    violations.sort(key=lambda r: (-r["crowded_sides"], -r["local_ratsnest_crossings"], r["ref"]))
    return {
        "ics_checked": len(details),
        "congested_count": len(violations),
        "max_crowded_sides": max((d["crowded_sides"] for d in details), default=0),
        "max_local_crossings": max((d["local_ratsnest_crossings"] for d in details), default=0),
        "neighbor_margin_mm": _r4(neighbor_margin_mm),
        "details": details,
        "violations": violations,
    }


def _compute_fine_pitch_bot_choke(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    escape_congestion: dict[str, Any],
    *,
    min_pads: int = 24,
    max_pitch_mm: float = 0.50,
    halo_mm: float = 2.0,
    min_halo_overlaps: int = 12,
    min_body_overlaps: int = 10,
    min_halo_coverage: float = 0.45,
    min_local_crossings: int = 50,
) -> dict[str, Any]:
    """Detect fine-pitch multi-pin ICs choked on the opposite side by dense passive clusters."""
    esc_by_ref = {str(d["ref"]): d for d in (escape_congestion.get("details") or [])}
    details: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []

    for ref in sorted(comps_info.keys()):
        info = comps_info[ref]
        if info["zone"] in ("CONNECTOR", "HMI_DISPLAY", "MOUNTING"):
            continue
        cpads = pads_by_ref.get(ref, [])
        if len(cpads) < int(min_pads):
            continue
        ed = esc_by_ref.get(ref)
        if ed is None:
            continue
        min_pitch = float(ed["min_pitch_mm"])
        if min_pitch > float(max_pitch_mm) + 1e-6:
            continue

        body = info["poly"]
        halo = body.buffer(float(halo_mm))
        halo_area = max(float(halo.area), 1e-6)
        body_area = max(float(body.area), 1e-6)

        opp_halo: list[dict[str, Any]] = []
        opp_body: list[dict[str, Any]] = []
        for oref in sorted(comps_info.keys()):
            other = comps_info[oref]
            if oref == ref or other["side"] == info["side"] or other["zone"] == "MOUNTING":
                continue
            if not other["poly"].intersects(halo):
                continue
            inter_h = other["poly"].intersection(halo)
            if inter_h.is_empty or float(inter_h.area) <= 0.01:
                continue
            opp_halo.append(other)
            if other["poly"].intersects(body):
                inter_b = other["poly"].intersection(body)
                if not inter_b.is_empty and float(inter_b.area) > 0.01:
                    opp_body.append(other)

        h_cnt = len(opp_halo)
        b_cnt = len(opp_body)
        h_cov = 0.0
        b_cov = 0.0
        if opp_halo:
            try:
                h_cov = float(unary_union([o["poly"].intersection(halo) for o in opp_halo]).area) / halo_area
            except Exception:
                h_cov = min(1.0, sum(float(o["poly"].intersection(halo).area) for o in opp_halo) / halo_area)
        if opp_body:
            try:
                b_cov = float(unary_union([o["poly"].intersection(body) for o in opp_body]).area) / body_area
            except Exception:
                b_cov = min(1.0, sum(float(o["poly"].intersection(body).area) for o in opp_body) / body_area)

        local_x = int(ed.get("local_ratsnest_crossings", 0))
        choked = (
            h_cnt >= int(min_halo_overlaps)
            and b_cnt >= int(min_body_overlaps)
            and h_cov >= float(min_halo_coverage) - 1e-6
            and local_x >= int(min_local_crossings)
        )
        ed["ic_bot_overlap_count"] = h_cnt
        ed["ic_body_bot_overlap_count"] = b_cnt
        ed["ic_bot_halo_coverage_ratio"] = _r4(h_cov)

        rec = {
            "ref": ref,
            "side": info["side"],
            "pad_count": len(cpads),
            "min_pitch_mm": _r4(min_pitch),
            "ic_bot_overlap_count": h_cnt,
            "ic_body_bot_overlap_count": b_cnt,
            "halo_coverage_ratio": _r4(h_cov),
            "body_coverage_ratio": _r4(b_cov),
            "local_ratsnest_crossings": local_x,
            "overlapping_refs": [o["ref"] for o in opp_halo],
            "choked": choked,
            "x": _r4(info["cx"]),
            "y": _r4(info["cy"]),
        }
        details.append(rec)
        if choked:
            violations.append(rec)

    violations.sort(key=lambda r: (-r["ic_bot_overlap_count"], -r["local_ratsnest_crossings"], r["ref"]))
    return {
        "passed": len(violations) == 0,
        "ics_checked": len(details),
        "choke_count": len(violations),
        "details": details,
        "violations": violations,
        "thresholds": {
            "min_pads": int(min_pads),
            "max_pitch_mm": _r4(max_pitch_mm),
            "halo_mm": _r4(halo_mm),
            "min_halo_overlaps": int(min_halo_overlaps),
            "min_body_overlaps": int(min_body_overlaps),
            "min_halo_coverage": _r4(min_halo_coverage),
            "min_local_crossings": int(min_local_crossings),
        },
    }


def _compute_th_backside_clearance(
    comps_info: dict[str, dict[str, Any]],
    all_pads: list[dict[str, Any]],
    *,
    min_drill_mm: float = 0.60,
    fillet_high_mm: float = 0.15,
    fillet_med_mm: float = 0.25,
) -> dict[str, Any]:
    """Check opposite-side SMD copper pads against through-hole solder-fillet clearance envelopes."""
    smd_by_side: dict[str, list[dict[str, Any]]] = {"TOP": [], "BOT": []}
    for p in all_pads:
        pref = str(p.get("ref") or "")
        info = comps_info.get(pref)
        if info is None or info["zone"] == "MOUNTING":
            continue
        if bool(p.get("th")) or float(p.get("hole", 0.0) or 0.0) > 1e-6:
            continue
        pg = p.get("g")
        if pg is None or pg.is_empty:
            continue
        smd_by_side.setdefault(info["side"], []).append(p)

    trees = {s: STRtree([p["g"] for p in ps]) for s, ps in smd_by_side.items() if ps}
    th_checked = 0
    violations: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str, str, str]] = set()

    for p in all_pads:
        hole = float(p.get("hole", 0.0) or 0.0)
        if not bool(p.get("th")) or hole < float(min_drill_mm) - 1e-6:
            continue
        pref = str(p.get("ref") or "")
        pinfo = comps_info.get(pref)
        if pinfo is None or pinfo["zone"] == "MOUNTING":
            continue
        pg = p.get("g")
        if pg is None or pg.is_empty:
            continue
        th_checked += 1
        opp_side = "BOT" if pinfo["side"] == "TOP" else "TOP"
        tree = trees.get(opp_side)
        if tree is None:
            continue
        cand_list = smd_by_side[opp_side]
        probe = pg.buffer(float(fillet_med_mm) + 0.02)
        for idx_raw in tree.query(probe):
            op = cand_list[int(idx_raw)]
            oref = str(op.get("ref") or "")
            if oref == pref:
                continue
            gap = float(pg.distance(op["g"]))
            if gap >= float(fillet_med_mm) - 1e-6:
                continue
            sev = "high" if gap < float(fillet_high_mm) - 1e-6 else "medium"
            ppin = str(p.get("pin") or "")
            opin = str(op.get("pin") or "")
            key = (pref, ppin, oref, opin)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            violations.append(
                {
                    "severity": sev,
                    "th_ref": pref,
                    "th_pin": ppin,
                    "th_drill_mm": _r4(hole),
                    "th_side": pinfo["side"],
                    "smd_ref": oref,
                    "smd_pin": opin,
                    "smd_side": opp_side,
                    "gap_mm": _r4(gap),
                    "required_mm": _r4(fillet_high_mm if sev == "high" else fillet_med_mm),
                    "x": _r4(0.5 * (float(p["c"][0]) + float(op["c"][0]))),
                    "y": _r4(0.5 * (float(p["c"][1]) + float(op["c"][1]))),
                }
            )

    violations.sort(key=lambda r: (0 if r["severity"] == "high" else 1, r["gap_mm"], r["th_ref"], r["smd_ref"]))
    high_cnt = sum(1 for v in violations if v["severity"] == "high")
    med_cnt = len(violations) - high_cnt
    return {
        "passed": high_cnt == 0,
        "th_pads_checked": th_checked,
        "overlap_count": len(violations),
        "high_count": high_cnt,
        "medium_count": med_cnt,
        "violations": violations,
        "thresholds": {
            "min_drill_mm": _r4(min_drill_mm),
            "fillet_high_mm": _r4(fillet_high_mm),
            "fillet_med_mm": _r4(fillet_med_mm),
        },
    }


def _parse_passive_ohms(comp: dict[str, Any]) -> float | None:
    """Parse resistance in ohms from passive value/comment fields only (never package/MPN)."""
    txt = " ".join(str(comp.get(k) or "") for k in ("val", "comment")).strip()
    if not txt:
        return None
    m = _RES_VALUE_RE.search(txt)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    unit = (m.group(2) or "").lower()
    if unit == "k":
        return val * 1e3
    if unit == "m":
        return val * 1e6
    return val


def _compute_galvanic_isolation_moat(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    all_pads: list[dict[str, Any]],
    *,
    moat_high_mm: float = 1.50,
    moat_med_mm: float = 2.00,
) -> dict[str, Any]:
    """Graph-partitioned same-layer galvanic isolation moat clearance audit (zero hardcoded net names)."""
    barriers: set[str] = set()
    for ref in sorted(comps_info.keys()):
        info = comps_info[ref]
        if info["zone"] == "MOUNTING":
            continue
        comp = info["comp"]
        pkg = str(comp.get("pkg") or "")
        meta = _comp_meta_text(comp)
        n_pads = len(pads_by_ref.get(ref, []))
        if n_pads < 4 or _ISO_EXCLUDE_RE.search(pkg) or _ISO_EXCLUDE_RE.search(meta):
            continue
        # Connectors are excluded unless integrated-magnetics jack packages
        if info["zone"] == "CONNECTOR" and not re.search(r"HR911", meta, re.IGNORECASE):
            continue
        if _ISO_XFMR_RE.search(meta) or _ISO_OPTO_RE.search(meta):
            barriers.add(ref)
        elif _ISO_T_REF_RE.match(ref) and not _ISO_T_NON_XFMR_RE.search(meta):
            barriers.add(ref)

    if not barriers:
        return {
            "passed": True,
            "barriers_detected": [],
            "bridges_excluded": [],
            "partition_pairs_checked": 0,
            "min_moat_clearance_mm": None,
            "high_count": 0,
            "medium_count": 0,
            "violations": [],
            "thresholds": {"moat_high_mm": _r4(moat_high_mm), "moat_med_mm": _r4(moat_med_mm)},
        }

    # Intentional high-voltage isolation bridges (Y/kV caps, large gnd-domain bleeder resistors)
    bridges: set[str] = set()
    for ref in sorted(comps_info.keys()):
        if ref in barriers:
            continue
        cpads = pads_by_ref.get(ref, [])
        if len(cpads) != 2:
            continue
        nets = sorted({str(p.get("net") or "").strip() for p in cpads if str(p.get("net") or "").strip()})
        if len(nets) != 2:
            continue
        gnd_flags = [is_gnd_plane_net(n) for n in nets]
        comp = comps_info[ref]["comp"]
        pkg = str(comp.get("pkg") or "")
        meta = _comp_meta_text(comp)
        if _CAP_REF_RE.match(ref) or re.match(r"^C[XY](?:\d|_|$)", ref, re.IGNORECASE):
            if _HV_BRIDGE_CAP_RE.search(meta) or (_LARGE_BRIDGE_PKG_RE.search(pkg) and any(gnd_flags)):
                bridges.add(ref)
        elif _RESISTOR_REF_RE.match(ref):
            ohms = _parse_passive_ohms(comp)
            if all(gnd_flags) and (_LARGE_BRIDGE_PKG_RE.search(pkg) or (ohms is not None and ohms >= 1000.0)):
                bridges.add(ref)

    # Union-Find over nets across non-barrier, non-bridge, non-connector components
    parent: dict[str, str] = {}

    def _find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[ra] = rb

    for ref in sorted(comps_info.keys()):
        info = comps_info[ref]
        if ref in barriers or ref in bridges or info["zone"] in ("CONNECTOR", "MOUNTING"):
            continue
        nets = sorted({str(p.get("net") or "").strip() for p in pads_by_ref.get(ref, []) if str(p.get("net") or "").strip()})
        for i, n in enumerate(nets):
            parent.setdefault(n, n)
            if i > 0:
                _union(nets[0], n)

    part_pad_count: dict[str, int] = collections.Counter()
    for p in all_pads:
        n = str(p.get("net") or "").strip()
        if n:
            parent.setdefault(n, n)
            part_pad_count[_find(n)] += 1

    # Compare each barrier's largest (primary/logic) partition against its isolated secondary partition(s).
    # Secondary sub-branches on the same isolated side are intentionally NOT compared against each other.
    active_barriers: list[str] = []
    pair_to_barriers: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
    for bref in sorted(barriers):
        b_nets = sorted({str(p.get("net") or "").strip() for p in pads_by_ref.get(bref, []) if str(p.get("net") or "").strip()})
        b_parts = sorted({_find(n) for n in b_nets}, key=lambda pt: (-part_pad_count[pt], pt))
        if len(b_parts) < 2:
            continue
        primary = b_parts[0]
        added = False
        for sec in b_parts[1:]:
            if part_pad_count[primary] >= 2 and part_pad_count[sec] >= 2:
                pkey = tuple(sorted((primary, sec)))
                pair_to_barriers[pkey].append(bref)
                added = True
        if added:
            active_barriers.append(bref)

    if not pair_to_barriers:
        return {
            "passed": True,
            "barriers_detected": [],
            "bridges_excluded": sorted(bridges),
            "partition_pairs_checked": 0,
            "min_moat_clearance_mm": None,
            "high_count": 0,
            "medium_count": 0,
            "violations": [],
            "thresholds": {"moat_high_mm": _r4(moat_high_mm), "moat_med_mm": _r4(moat_med_mm)},
        }

    excluded_refs = barriers | bridges
    by_layer: dict[str, dict[str, list[dict[str, Any]]]] = {"TOP": collections.defaultdict(list), "BOT": collections.defaultdict(list)}
    for p in all_pads:
        pref = str(p.get("ref") or "")
        if pref in excluded_refs:
            continue
        if pref not in comps_info and not pref.startswith("_"):
            continue
        if pref in comps_info and comps_info[pref]["zone"] == "MOUNTING":
            continue
        pg = p.get("g")
        if pg is None or pg.is_empty:
            continue
        net = str(p.get("net") or "").strip()
        if not net:
            continue
        pt = _find(net)
        for lay in (set(p.get("layers") or []) & {"TOP", "BOT"}):
            by_layer[lay][pt].append(p)

    # Deduplicate to worst violating pair per (ref_a, ref_b, layer)
    worst_comp_pair: dict[tuple[str, str, str], dict[str, Any]] = {}
    min_moat: float | None = None
    probe_r = float(moat_med_mm) + 0.05

    for (pa, pb), brefs in sorted(pair_to_barriers.items()):
        for lay in ("TOP", "BOT"):
            ps_a = by_layer[lay].get(pa) or []
            ps_b = by_layer[lay].get(pb) or []
            if not ps_a or not ps_b:
                continue
            tb = STRtree([p["g"] for p in ps_b])
            found_close = False
            for p1 in ps_a:
                r1 = str(p1["ref"])
                for idx_raw in tb.query(p1["g"].buffer(probe_r)):
                    p2 = ps_b[int(idx_raw)]
                    r2 = str(p2["ref"])
                    if r1 == r2:
                        continue
                    d = float(p1["g"].distance(p2["g"]))
                    if min_moat is None or d < min_moat:
                        min_moat = d
                    if d >= float(moat_med_mm) - 1e-6:
                        continue
                    found_close = True
                    sev = "high" if d < float(moat_high_mm) - 1e-6 else "medium"
                    ra, rb = (r1, r2) if r1 < r2 else (r2, r1)
                    ckey = (ra, rb, lay)
                    prev = worst_comp_pair.get(ckey)
                    if prev is None or d < prev["gap_mm"]:
                        worst_comp_pair[ckey] = {
                            "severity": sev,
                            "layer": lay,
                            "ref_a": r1,
                            "pin_a": str(p1.get("pin") or ""),
                            "net_a": str(p1.get("net") or ""),
                            "ref_b": r2,
                            "pin_b": str(p2.get("pin") or ""),
                            "net_b": str(p2.get("net") or ""),
                            "gap_mm": _r4(d),
                            "required_mm": _r4(moat_high_mm if sev == "high" else moat_med_mm),
                            "barrier_refs": sorted(set(brefs)),
                            "x": _r4(0.5 * (float(p1["c"][0]) + float(p2["c"][0]))),
                            "y": _r4(0.5 * (float(p1["c"][1]) + float(p2["c"][1]))),
                        }
            # When no pads are within probe_r, still track exact cross-component minimum clearance
            if not found_close:
                for p1 in ps_a:
                    r1 = str(p1["ref"])
                    try:
                        raw_res = tb.query_nearest(p1["g"], all_matches=True)
                        cands = [int(v) for v in raw_res.tolist()]
                    except Exception:
                        cands = []
                    cross_cands = [idx_c for idx_c in cands if str(ps_b[idx_c]["ref"]) != r1]
                    if not cross_cands:
                        # A same-component pad (e.g. integrated-LED connector pin) can mask the true nearest cross-component pad
                        cross_cands = [idx_c for idx_c, p2 in enumerate(ps_b) if str(p2["ref"]) != r1]
                    for idx_c in cross_cands:
                        p2 = ps_b[idx_c]
                        d = float(p1["g"].distance(p2["g"]))
                        if min_moat is None or d < min_moat:
                            min_moat = d

    violations = sorted(
        worst_comp_pair.values(),
        key=lambda r: (0 if r["severity"] == "high" else 1, r["gap_mm"], r["ref_a"], r["ref_b"]),
    )
    high_cnt = sum(1 for v in violations if v["severity"] == "high")
    med_cnt = len(violations) - high_cnt
    return {
        "passed": high_cnt == 0,
        "barriers_detected": active_barriers,
        "bridges_excluded": sorted(bridges),
        "partition_pairs_checked": len(pair_to_barriers),
        "min_moat_clearance_mm": _r4(min_moat) if min_moat is not None else None,
        "high_count": high_cnt,
        "medium_count": med_cnt,
        "violations": violations,
        "thresholds": {
            "moat_high_mm": _r4(moat_high_mm),
            "moat_med_mm": _r4(moat_med_mm),
        },
    }


def _compute_domain_boundary(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    *,
    bridge_max_mm: float = 15.0,
) -> dict[str, Any]:
    """Audit split Analog/Digital domain hull overlap and star-bridge passive placement."""
    all_nets: set[str] = set()
    comp_nets: dict[str, set[str]] = {}
    for ref, info in comps_info.items():
        if info["zone"] == "MOUNTING":
            continue
        ns = {str(p.get("net") or "").strip() for p in pads_by_ref.get(ref, []) if str(p.get("net") or "").strip()}
        comp_nets[ref] = ns
        all_nets.update(ns)

    agnd_nets = {n for n in all_nets if _ANALOG_DOMAIN_GND_RE.match(n)}
    dgnd_nets = {n for n in all_nets if _DIGITAL_DOMAIN_GND_RE.match(n)}
    apwr_nets = {n for n in all_nets if _ANALOG_DOMAIN_PWR_RE.match(n)}
    dpwr_cands = {n for n in all_nets if _DIGITAL_DOMAIN_PWR_RE.match(n) and n not in apwr_nets}

    # Only treat a rail as digital if it connects to at least one component referencing DGND (and no AGND)
    dpwr_nets: set[str] = set()
    if dgnd_nets:
        for ref, ns in comp_nets.items():
            if (ns & dgnd_nets) and not (ns & agnd_nets):
                dpwr_nets.update(ns & dpwr_cands)
    else:
        dpwr_nets = dpwr_cands

    has_split = bool((agnd_nets and dgnd_nets) or (apwr_nets and dpwr_nets))
    if not has_split:
        return {
            "split_detected": False,
            "pure_analog_count": 0,
            "pure_digital_count": 0,
            "hull_overlap_area_mm2": None,
            "bridge_details": [],
            "stranded_bridges": [],
            "stranded_count": 0,
        }

    analog_domain_nets = agnd_nets | apwr_nets
    digital_domain_nets = dgnd_nets | dpwr_nets

    pure_analog: list[dict[str, Any]] = []
    pure_digital: list[dict[str, Any]] = []
    bridge_passives: list[dict[str, Any]] = []

    for ref in sorted(comp_nets.keys()):
        ns = comp_nets[ref]
        has_a = bool(ns & analog_domain_nets)
        has_d = bool(ns & digital_domain_nets)
        info = comps_info[ref]
        if has_a and not has_d:
            pure_analog.append(info)
        elif has_d and not has_a:
            pure_digital.append(info)
        elif has_a and has_d:
            cpads = pads_by_ref.get(ref, [])
            is_bridge_passive = (
                len(cpads) == 2
                and bool(re.match(r"^(?:R|L|FB|NT|JP)(?:\d|_|$)", ref, re.IGNORECASE))
                and ((bool(ns & agnd_nets) and bool(ns & dgnd_nets)) or (bool(ns & apwr_nets) and bool(ns & dpwr_nets)))
            )
            if is_bridge_passive:
                bridge_passives.append(info)

    if len(pure_analog) < 3 or len(pure_digital) < 3:
        return {
            "split_detected": False,
            "pure_analog_count": len(pure_analog),
            "pure_digital_count": len(pure_digital),
            "hull_overlap_area_mm2": None,
            "bridge_details": [],
            "stranded_bridges": [],
            "stranded_count": 0,
        }

    analog_hull = unary_union([c["poly"] for c in pure_analog]).convex_hull
    digital_hull = unary_union([c["poly"] for c in pure_digital]).convex_hull
    inter = analog_hull.intersection(digital_hull)
    overlap_area = float(inter.area) if not inter.is_empty else 0.0

    bridge_details: list[dict[str, Any]] = []
    stranded: list[dict[str, Any]] = []
    for br in bridge_passives:
        ref = br["ref"]
        d_a = float(br["poly"].distance(analog_hull))
        d_d = float(br["poly"].distance(digital_hull))
        bridged = sorted(comp_nets[ref] & (analog_domain_nets | digital_domain_nets))
        is_stranded = d_a > float(bridge_max_mm) + 1e-6
        rec = {
            "ref": ref,
            "nets": bridged,
            "dist_to_analog_hull_mm": _r4(d_a),
            "dist_to_digital_hull_mm": _r4(d_d),
            "limit_mm": _r4(bridge_max_mm),
            "stranded": is_stranded,
            "x": _r4(br["cx"]),
            "y": _r4(br["cy"]),
        }
        bridge_details.append(rec)
        if is_stranded:
            stranded.append(rec)
    stranded.sort(key=lambda r: (-r["dist_to_analog_hull_mm"], r["ref"]))

    return {
        "split_detected": True,
        "pure_analog_count": len(pure_analog),
        "pure_digital_count": len(pure_digital),
        "analog_hull_area_mm2": _r4(float(analog_hull.area)),
        "digital_hull_area_mm2": _r4(float(digital_hull.area)),
        "hull_overlap_area_mm2": _r4(overlap_area),
        "bridge_details": bridge_details,
        "stranded_bridges": stranded,
        "stranded_count": len(stranded),
    }


def _compute_engineering(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    all_pads: list[dict[str, Any]],
    diff_nets: set[str],
    outline_poly: Polygon | None,
    body_db: dict[str, list[Any]] | None,
    placements: dict[str, Any],
    decap_max_mm: float,
    xtal_max_mm: float,
    rf_noise_min_mm: float,
    sw_ic_ind_pwr_nets: dict[str, set[str]] | None = None,
    async_boost_rectifiers: dict[str, list[str]] | None = None,
    npth_holes: list[dict[str, Any]] | None = None,
    boost_out_cap_max_mm: float = 8.0,
) -> dict[str, Any]:
    """Evaluate connector ergonomics, decap/clock proximity, domain isolation, power flow, backside shadow, TP stubs, and board balance."""
    # IC pad lookup by net (for decap and crystal pairing)
    ic_pads_by_net: dict[str, list[tuple[str, tuple[float, float]]]] = collections.defaultdict(list)
    ic_refs: set[str] = set()
    for ref in sorted(comps_info.keys()):
        cpads = pads_by_ref.get(ref, [])
        if (_IC_REF_RE.match(ref) or _REGULATOR_REF_RE.match(ref)) and len(cpads) >= 4:
            ic_refs.add(ref)
            for p in cpads:
                net = str(p.get("net") or "").strip()
                if net and not _NC_NET_RE.match(net):
                    ic_pads_by_net[net].append((ref, (float(p["c"][0]), float(p["c"][1]))))

    # 1. Connectors & edge alignment / exit corridor blocking (with optional 3D envelope support)
    connectors = [comps_info[r] for r in sorted(comps_info.keys()) if comps_info[r]["zone"] == "CONNECTOR"]
    edge_aligned = 0
    corridor_blocked = 0
    edge_aligned_conn_refs: set[str] = set()
    connector_details: list[dict[str, Any]] = []
    if outline_poly is not None:
        ext = outline_poly.exterior
        blockers_by_side: dict[str, list[dict[str, Any]]] = {"TOP": [], "BOT": []}
        for ref in sorted(comps_info.keys()):
            info = comps_info[ref]
            if info["zone"] in ("CONNECTOR", "MOUNTING", "PASSIVE", "DECAP"):
                continue
            blockers_by_side.setdefault(info["side"], []).append(info)

        for conn in connectors:
            body = conn["poly"]
            raw_dist_edge, dist_edge, align_src = _connector_effective_edge_dist(
                conn, outline_poly, body_db, placements
            )
            aligned = dist_edge <= 3.0
            if aligned:
                edge_aligned += 1
                edge_aligned_conn_refs.add(conn["ref"])

            blocked_by: list[str] = []
            if 0.25 < dist_edge <= 20.0:
                c_pt = body.centroid
                proj_d = ext.project(c_pt)
                edge_pt = ext.interpolate(proj_d)
                seg = LineString([(c_pt.x, c_pt.y), (edge_pt.x, edge_pt.y)])
                bminx, bminy, bmaxx, bmaxy = body.bounds
                half_w = max(0.8, min(3.5, 0.35 * min(bmaxx - bminx, bmaxy - bminy)))
                corridor = seg.buffer(half_w, cap_style=2).difference(body)
                if not corridor.is_empty:
                    for blk in blockers_by_side.get(conn["side"], []):
                        if blk["ref"] == conn["ref"]:
                            continue
                        if blk["poly"].intersects(corridor) and blk["poly"].intersection(corridor).area > 0.05:
                            blocked_by.append(blk["ref"])
            if blocked_by:
                corridor_blocked += 1
            connector_details.append(
                {
                    "ref": conn["ref"],
                    "side": conn["side"],
                    "edge_dist_mm": _r4(dist_edge),
                    "raw_edge_dist_mm": _r4(raw_dist_edge),
                    "edge_aligned_source": align_src,
                    "edge_aligned": aligned,
                    "corridor_blockers": sorted(blocked_by),
                }
            )
    connector_details.sort(key=lambda r: (-r["edge_dist_mm"], r["ref"]))

    # 2. Decoupling capacitor proximity to nearest IC power pad (or async Boost rectifier diode) on same rail
    rect_pads_by_rail: dict[str, list[tuple[str, tuple[float, float]]]] = collections.defaultdict(list)
    for rail, drefs in (async_boost_rectifiers or {}).items():
        for dref in drefs:
            for p in pads_by_ref.get(dref, []):
                if str(p.get("net") or "").strip() == rail:
                    rect_pads_by_rail[rail].append((dref, (float(p["c"][0]), float(p["c"][1]))))

    decap_dists: list[float] = []
    decap_within = 0
    decap_violations: list[dict[str, Any]] = []
    decap_unpaired = 0
    for info in comps_info.values():
        if info["zone"] != "DECAP":
            continue
        cpads = pads_by_ref.get(info["ref"], [])
        pwr_pads = [
            p
            for p in cpads
            if (net := str(p.get("net") or "").strip())
            and is_power_or_gnd_net(net)
            and not is_gnd_plane_net(net)
        ]
        if not pwr_pads:
            continue
        best_dist: float | None = None
        best_ic = ""
        best_rail = ""
        best_xy = (info["cx"], info["cy"])
        best_rect_dist: float | None = None
        best_rect_ref = ""
        best_rect_rail = ""
        best_rect_xy = (info["cx"], info["cy"])
        for pp in pwr_pads:
            rail = str(pp["net"]).strip()
            px, py = float(pp["c"][0]), float(pp["c"][1])
            for ic_ref, (ix, iy) in ic_pads_by_net.get(rail, []):
                d = math.hypot(px - ix, py - iy)
                if best_dist is None or d < best_dist:
                    best_dist = d
                    best_ic = ic_ref
                    best_rail = rail
                    best_xy = (px, py)
            for dref, (dx, dy) in rect_pads_by_rail.get(rail, []):
                d = math.hypot(px - dx, py - dy)
                if best_rect_dist is None or d < best_rect_dist:
                    best_rect_dist = d
                    best_rect_ref = dref
                    best_rect_rail = rail
                    best_rect_xy = (px, py)
        if best_rect_dist is not None and best_rect_dist <= float(boost_out_cap_max_mm) + 1e-6:
            # Valid asynchronous Boost output filter capacitor placed next to its rectifier diode.
            decap_dists.append(best_rect_dist)
            decap_within += 1
            continue
        if best_dist is None:
            if best_rect_dist is None:
                decap_unpaired += 1
                continue
            decap_dists.append(best_rect_dist)
            decap_violations.append(
                {
                    "ref": info["ref"],
                    "rail": best_rect_rail,
                    "nearest_ic": best_rect_ref,
                    "dist_mm": _r4(best_rect_dist),
                    "limit_mm": _r4(boost_out_cap_max_mm),
                    "x": _r4(best_rect_xy[0]),
                    "y": _r4(best_rect_xy[1]),
                    "paired_kind": "boost_rectifier",
                }
            )
            continue
        decap_dists.append(best_dist)
        if best_dist <= float(decap_max_mm) + 1e-6:
            decap_within += 1
        else:
            vrec: dict[str, Any] = {
                "ref": info["ref"],
                "rail": best_rail,
                "nearest_ic": best_ic,
                "dist_mm": _r4(best_dist),
                "limit_mm": _r4(decap_max_mm),
                "x": _r4(best_xy[0]),
                "y": _r4(best_xy[1]),
            }
            if best_rect_dist is not None:
                vrec["nearest_rectifier"] = best_rect_ref
                vrec["nearest_rectifier_dist_mm"] = _r4(best_rect_dist)
                vrec["rectifier_limit_mm"] = _r4(boost_out_cap_max_mm)
            decap_violations.append(vrec)
    decap_violations.sort(key=lambda r: (-r["dist_mm"], r["ref"]))

    # 3. Crystal / clock proximity, pair X-crossover, and load-cap proximity
    power_sw_comps = [info for info in comps_info.values() if info["zone"] == "POWER_SW"]
    clock_details: list[dict[str, Any]] = []
    clock_within = 0
    clock_paired_total = 0
    clock_crossings = 0
    load_cap_details: list[dict[str, Any]] = []
    load_cap_violations: list[dict[str, Any]] = []
    xtal_load_cap_max_mm = 3.0
    for info in comps_info.values():
        if info["zone"] != "CLOCK":
            continue
        cpads = pads_by_ref.get(info["ref"], [])
        sig_pads = [
            p
            for p in cpads
            if (net := str(p.get("net") or "").strip())
            and not _NC_NET_RE.match(net)
            and not is_power_or_gnd_net(net)
        ]
        best_dist = None
        best_ic = ""
        shared_nets: set[str] = set()
        for sp in sig_pads:
            net = str(sp["net"]).strip()
            sx, sy = float(sp["c"][0]), float(sp["c"][1])
            for ic_ref, (ix, iy) in ic_pads_by_net.get(net, []):
                if ic_ref == info["ref"]:
                    continue
                shared_nets.add(net)
                d = math.hypot(sx - ix, sy - iy)
                if best_dist is None or d < best_dist:
                    best_dist = d
                    best_ic = ic_ref

        # Pairwise segment X-crossover check between crystal signal pads and paired IC pads
        pair_crossing = False
        crossing_nets: list[str] = []
        if best_ic:
            ic_segs: list[tuple[str, LineString]] = []
            seen_seg_nets: set[str] = set()
            for sp in sig_pads:
                net = str(sp["net"]).strip()
                if net in seen_seg_nets:
                    continue
                cands = [(ix, iy) for iref, (ix, iy) in ic_pads_by_net.get(net, []) if iref == best_ic]
                if not cands:
                    continue
                seen_seg_nets.add(net)
                sx, sy = float(sp["c"][0]), float(sp["c"][1])
                tx, ty = min(cands, key=lambda pt: math.hypot(sx - pt[0], sy - pt[1]))
                if math.hypot(tx - sx, ty - sy) > 1e-4:
                    ic_segs.append((net, LineString([(sx, sy), (tx, ty)])))
            for i_s in range(len(ic_segs)):
                for j_s in range(i_s + 1, len(ic_segs)):
                    if ic_segs[i_s][1].crosses(ic_segs[j_s][1]):
                        pair_crossing = True
                        crossing_nets = sorted((ic_segs[i_s][0], ic_segs[j_s][0]))
                        break
                if pair_crossing:
                    break
        if pair_crossing:
            clock_crossings += 1

        # Crystal load capacitors (2-pin C* bridging a crystal signal net and GND)
        xtal_sig_coords: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
        for sp in sig_pads:
            xtal_sig_coords[str(sp["net"]).strip()].append((float(sp["c"][0]), float(sp["c"][1])))
        if xtal_sig_coords:
            for cref in sorted(comps_info.keys()):
                if not _CAP_REF_RE.match(cref):
                    continue
                cap_pads = pads_by_ref.get(cref, [])
                if len(cap_pads) != 2:
                    continue
                cnets = [str(p.get("net") or "").strip() for p in cap_pads]
                gnd_idx = [i for i, n in enumerate(cnets) if is_gnd_plane_net(n)]
                if len(gnd_idx) != 1:
                    continue
                sidx = 1 - gnd_idx[0]
                snet = cnets[sidx]
                if snet not in xtal_sig_coords:
                    continue
                cx_p, cy_p = float(cap_pads[sidx]["c"][0]), float(cap_pads[sidx]["c"][1])
                ld_dist = min(math.hypot(cx_p - xx, cy_p - xy) for xx, xy in xtal_sig_coords[snet])
                lc_ok = ld_dist <= xtal_load_cap_max_mm + 1e-6
                lc_rec = {
                    "xtal_ref": info["ref"],
                    "cap_ref": cref,
                    "net": snet,
                    "dist_mm": _r4(ld_dist),
                    "limit_mm": _r4(xtal_load_cap_max_mm),
                    "within_limit": lc_ok,
                    "x": _r4(cx_p),
                    "y": _r4(cy_p),
                }
                load_cap_details.append(lc_rec)
                if not lc_ok:
                    load_cap_violations.append(lc_rec)

        edge_d = float(info["poly"].distance(outline_poly.exterior)) if outline_poly is not None else None
        pwr_d = min((float(info["poly"].distance(sw["poly"])) for sw in power_sw_comps), default=None)
        within_limit = True
        if best_dist is not None:
            clock_paired_total += 1
            within_limit = best_dist <= float(xtal_max_mm) + 1e-6
            if within_limit:
                clock_within += 1
        clock_details.append(
            {
                "ref": info["ref"],
                "nearest_ic": best_ic or None,
                "dist_to_ic_mm": _r4(best_dist) if best_dist is not None else None,
                "limit_mm": _r4(xtal_max_mm),
                "shared_nets": sorted(shared_nets),
                "pair_crossing": pair_crossing,
                "crossing_nets": crossing_nets,
                "edge_dist_mm": _r4(edge_d) if edge_d is not None else None,
                "power_sw_dist_mm": _r4(pwr_d) if pwr_d is not None else None,
                "within_limit": within_limit,
            }
        )
    clock_details.sort(key=lambda r: (r["within_limit"], not r["pair_crossing"], -(r["dist_to_ic_mm"] or 0.0), r["ref"]))
    load_cap_violations.sort(key=lambda r: (-r["dist_mm"], r["xtal_ref"], r["cap_ref"]))

    # 4. RF / Analog vs switching-power isolation
    sens_comps = [info for info in comps_info.values() if info["zone"] in ("RF", "ANALOG_SENS")]
    rf_analog_min: float | None = None
    isolation_violations: list[dict[str, Any]] = []
    for sens in sens_comps:
        for sw in power_sw_comps:
            if sens["ref"] == sw["ref"]:
                continue
            d = float(sens["poly"].distance(sw["poly"]))
            if rf_analog_min is None or d < rf_analog_min:
                rf_analog_min = d
            if d < float(rf_noise_min_mm) - 1e-6:
                sc, wc = sens["poly"].centroid, sw["poly"].centroid
                isolation_violations.append(
                    {
                        "sens_ref": sens["ref"],
                        "sens_zone": sens["zone"],
                        "power_ref": sw["ref"],
                        "dist_mm": _r4(d),
                        "min_required_mm": _r4(rf_noise_min_mm),
                        "x": _r4(0.5 * (sc.x + wc.x)),
                        "y": _r4(0.5 * (sc.y + wc.y)),
                    }
                )
    isolation_violations.sort(key=lambda r: (r["dist_mm"], r["sens_ref"], r["power_ref"]))

    # 5. Power / thermal flow monotonicity (power_input -> power_stage -> MCU_DIG)
    power_in_pts: list[tuple[float, float]] = []
    for conn in connectors:
        cpads = pads_by_ref.get(conn["ref"], [])
        if any(_PWR_INPUT_HIGH_RE.search(str(p.get("net") or "")) for p in cpads):
            power_in_pts.append((conn["cx"], conn["cy"]))
    if not power_in_pts:
        for conn in connectors:
            cpads = pads_by_ref.get(conn["ref"], [])
            if any(is_power_or_gnd_net(str(p.get("net") or "")) and not is_gnd_plane_net(str(p.get("net") or "")) for p in cpads):
                power_in_pts.append((conn["cx"], conn["cy"]))

    stage_pts = [(sw["cx"], sw["cy"]) for sw in power_sw_comps]
    if not stage_pts:
        for info in comps_info.values():
            if (_IC_REF_RE.match(info["ref"]) or _REGULATOR_REF_RE.match(info["ref"])) and (
                _REGULATOR_REF_RE.match(info["ref"]) or _LDO_META_RE.search(_comp_meta_text(info["comp"]))
            ):
                stage_pts.append((info["cx"], info["cy"]))

    load_pts = [(info["cx"], info["cy"]) for info in comps_info.values() if info["zone"] == "MCU_DIG"]

    def _mean_pt(pts: list[tuple[float, float]]) -> tuple[float, float]:
        return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))

    power_flow_score: float | None = None
    power_flow_chain: dict[str, list[float]] | None = None
    if power_in_pts and stage_pts and load_pts:
        p_in = _mean_pt(power_in_pts)
        p_sw = _mean_pt(stage_pts)
        p_ld = _mean_pt(load_pts)
        v1x, v1y = p_sw[0] - p_in[0], p_sw[1] - p_in[1]
        v2x, v2y = p_ld[0] - p_sw[0], p_ld[1] - p_sw[1]
        l1 = math.hypot(v1x, v1y)
        l2 = math.hypot(v2x, v2y)
        if l1 > 0.5 and l2 > 0.5:
            cos_theta = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))
            power_flow_score = round(0.5 * (cos_theta + 1.0), 4)
            power_flow_chain = {
                "input": [_r4(p_in[0]), _r4(p_in[1])],
                "stage": [_r4(p_sw[0]), _r4(p_sw[1])],
                "load": [_r4(p_ld[0]), _r4(p_ld[1])],
            }

    # 6. Connector backside shadow (opposite-side components under large/TH/recessed connectors)
    connector_backside_shadow = _compute_connector_backside_shadow(comps_info, pads_by_ref)

    # 7. Fixed test-point stub lengths
    fixed_tp_stubs = _compute_fixed_tp_stubs(all_pads, comps_info, pads_by_ref, diff_nets)

    # 8. Board spatial balance & unnecessary double-sided stacking
    board_balance = _compute_board_balance(comps_info, pads_by_ref, outline_poly, edge_aligned_conn_refs)

    # 9. Internal-regulator/VREF local bypass caps and per-IC power-pin coverage
    local_bypass_caps, ic_power_pin_decap = _compute_local_bypass_and_ic_decap(
        comps_info,
        pads_by_ref,
        all_pads,
        ic_refs,
        bypass_max_mm=decap_max_mm,
        sw_ic_ind_pwr_nets=sw_ic_ind_pwr_nets,
    )

    # 10. Bare-glass FPC display fold envelopes and mounting-hole TH intrusions
    display_envelopes = _compute_display_envelopes(
        comps_info, pads_by_ref, outline_poly, npth_holes=npth_holes
    )

    # 11. Rotary encoder / potentiometer knob pitch and local RC clustering
    rotary_encoders = _compute_rotary_encoders(comps_info, pads_by_ref)

    # 12. Edge-launch RF / coaxial connector wrench pitch and outward orientation
    rf_connectors = _compute_rf_connectors(comps_info, pads_by_ref, outline_poly, body_db, placements)

    # 12b. Non-RF side-entry board-edge connector outward orientation (when inferable)
    edge_connectors_orientation = _compute_edge_connectors_orientation(
        comps_info, pads_by_ref, outline_poly, body_db, placements
    )

    # 13. Analog / Digital domain boundary & star-bridge passive audit
    domain_boundary = _compute_domain_boundary(comps_info, pads_by_ref)

    return {
        "edge_connectors_total": len(connectors),
        "edge_aligned_count": edge_aligned,
        "corridor_blocked_count": corridor_blocked,
        "connector_details": connector_details,
        "decap_total": len(decap_dists),
        "decap_unpaired_count": decap_unpaired,
        "decap_within_limit": decap_within,
        "decap_limit_mm": _r4(decap_max_mm),
        "decap_max_mm": _r4(max(decap_dists)) if decap_dists else None,
        "decap_avg_mm": _r4(sum(decap_dists) / len(decap_dists)) if decap_dists else None,
        "decap_violations": decap_violations,
        "local_bypass_caps": local_bypass_caps,
        "ic_power_pin_decap_max_mm": ic_power_pin_decap["max_mm"],
        "ic_power_pin_far_count": ic_power_pin_decap["far_pin_count"],
        "ic_power_pin_decap": ic_power_pin_decap,
        "clock_total": clock_paired_total,
        "clock_comp_count": len(clock_details),
        "clock_within_limit": clock_within,
        "clock_crossings": clock_crossings,
        "clock_limit_mm": _r4(xtal_max_mm),
        "clock_details": clock_details,
        "load_cap_far_count": len(load_cap_violations),
        "load_cap_details": load_cap_details,
        "load_cap_violations": load_cap_violations,
        "rf_analog_to_power_min_mm": _r4(rf_analog_min) if rf_analog_min is not None else None,
        "rf_noise_min_mm": _r4(rf_noise_min_mm),
        "isolation_ok": len(isolation_violations) == 0,
        "isolation_violations": isolation_violations,
        "power_flow_score": power_flow_score,
        "power_flow_chain": power_flow_chain,
        "connector_backside_shadow": connector_backside_shadow,
        "fixed_tp_stubs": fixed_tp_stubs,
        "board_balance": board_balance,
        "display_envelopes": display_envelopes,
        "rotary_encoders": rotary_encoders,
        "rf_connectors": rf_connectors,
        "edge_connectors_orientation": edge_connectors_orientation,
        "domain_boundary": domain_boundary,
    }


def _audit_placement_core(
    board: dict[str, Any],
    *,
    placements: dict[str, Any] | None = None,
    ref_board: dict[str, Any] | None = None,
    body_db: dict[str, list[Any]] | None = None,
    min_courtyard_gap_mm: float = 0.25,
    edge_clearance_mm: float = 0.25,
    hole_head_diameter_mm: float = 4.5,
    decap_max_mm: float = 3.0,
    xtal_max_mm: float = 6.0,
    rf_noise_min_mm: float = 6.0,
    density_target_pct: float = 60.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run full audit and also return internal geometry context for rendering."""
    pl = placements or {}
    comps_raw = _board_comps(board)
    board_norm = board if isinstance(board.get("comps"), dict) else dict(board, comps=comps_raw)
    outline_poly = _poly_from_spec(board_norm.get("outline"))

    all_pads = effective_pad_geoms(board_norm, placements=pl)
    pads_by_ref: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for p in all_pads:
        pads_by_ref[str(p["ref"])].append(p)

    skipped_dnp_refs: list[str] = []
    comps_info: dict[str, dict[str, Any]] = {}
    zones: dict[str, str] = {}
    switching_nets, _topo_sw_ics, sw_ic_ind_pwr_nets, async_boost_rectifiers = _collect_switching_topology_ex(
        comps_raw
    )
    one_hop_analog_refs = _collect_one_hop_analog_refs(comps_raw, switching_nets=switching_nets)

    for ref, comp in comps_raw.items():
        sref = str(ref)
        if sref.startswith("_"):
            continue
        if is_component_dnp(comp):
            skipped_dnp_refs.append(sref)
            continue
        ov = pl.get(sref)
        cpads = pads_by_ref.get(sref, [])
        body_poly, (cx, cy), side = _compute_comp_body_poly(comp, ov, cpads)
        _px, _py, rot_deg, mir_flag, vrot_deg = resolve_comp_pose(comp, ov)
        zone = classify_component_zone(
            sref,
            comp,
            switching_nets=switching_nets,
            one_hop_analog_refs=one_hop_analog_refs,
        )
        zones[sref] = zone
        comps_info[sref] = {
            "ref": sref,
            "comp": comp,
            "poly": body_poly,
            "cx": cx,
            "cy": cy,
            "rot": rot_deg,
            "vrot": vrot_deg,
            "mir": mir_flag,
            "side": side,
            "zone": zone,
        }

    skipped_dnp_refs.sort()
    active_refs = set(comps_info.keys())
    findings: list[dict[str, Any]] = []
    finding_seq = 0

    def _add_finding(
        severity: str,
        category: str,
        title: str,
        detail: str,
        x: float,
        y: float,
        layer: str,
        ref: str = "",
        net: str = "",
    ) -> None:
        nonlocal finding_seq
        finding_seq += 1
        findings.append(
            {
                "id": f"PL-{finding_seq:04d}",
                "severity": severity,
                "category": category,
                "title": title,
                "detail": detail,
                "x": _r4(x),
                "y": _r4(y),
                "layer": layer,
                "ref": ref,
                "net": net,
            }
        )

    # ------------------------------------------------------------------
    # Dimension 1: Hard Mechanical Zero-Collision
    # ------------------------------------------------------------------
    body_overlaps: list[dict[str, Any]] = []
    overlapping_pairs: set[tuple[str, str]] = set()
    for side in ("TOP", "BOT"):
        side_items = [i for i in comps_info.values() if i["side"] == side and i["zone"] != "MOUNTING"]
        if len(side_items) < 2:
            continue
        tree = STRtree([it["poly"] for it in side_items])
        for i, a in enumerate(side_items):
            for j_raw in tree.query(a["poly"]):
                j = int(j_raw)
                if j <= i:
                    continue
                b = side_items[j]
                if not a["poly"].intersects(b["poly"]):
                    continue
                inter = a["poly"].intersection(b["poly"])
                area = float(inter.area) if not inter.is_empty else 0.0
                if area <= 0.01:
                    continue
                if _is_intentional_nested(a["ref"], a["comp"], a["poly"], b["ref"], b["comp"], b["poly"], area):
                    continue
                ic = inter.centroid
                ra, rb = sorted((a["ref"], b["ref"]))
                overlapping_pairs.add((ra, rb))
                body_overlaps.append(
                    {
                        "ref_a": ra,
                        "ref_b": rb,
                        "side": side,
                        "overlap_mm2": _r4(area),
                        "x": _r4(ic.x),
                        "y": _r4(ic.y),
                    }
                )
    body_overlaps.sort(key=lambda r: (-r["overlap_mm2"], r["ref_a"], r["ref_b"]))
    for ovr in body_overlaps:
        _add_finding(
            "error",
            "BODY_OVERLAP",
            f"Body overlap: {ovr['ref_a']} & {ovr['ref_b']}",
            f"Same-side ({ovr['side']}) courtyard overlap area {ovr['overlap_mm2']:.3f} mm^2",
            ovr["x"],
            ovr["y"],
            ovr["side"],
            ref=f"{ovr['ref_a']},{ovr['ref_b']}",
        )

    # 3D body overlaps (optional body_db)
    body_3d_overlaps: list[dict[str, Any]] = []
    if body_db:
        b3d_rep = check_body_collisions(
            board,
            body_db,
            placements=pl,
            clearance_mm=0.0,
            skip_dnp=True,
        )
        for col in b3d_rep.get("collisions", []):
            if float(col.get("overlap_mm2", 0.0)) <= 0.01:
                continue
            ra, rb = str(col["ref_a"]), str(col["ref_b"])
            ca = comps_info.get(ra)
            cb = comps_info.get(rb)
            cx_m = 0.5 * ((ca["cx"] if ca else 0.0) + (cb["cx"] if cb else 0.0))
            cy_m = 0.5 * ((ca["cy"] if ca else 0.0) + (cb["cy"] if cb else 0.0))
            rec = {
                "ref_a": ra,
                "ref_b": rb,
                "side": col["side"],
                "overlap_mm2": _r4(col["overlap_mm2"]),
                "x": _r4(cx_m),
                "y": _r4(cy_m),
            }
            body_3d_overlaps.append(rec)
            _add_finding(
                "error",
                "BODY_3D_OVERLAP",
                f"3D body overlap: {ra} & {rb}",
                f"3D envelope overlap area {rec['overlap_mm2']:.3f} mm^2 on {rec['side']}",
                rec["x"],
                rec["y"],
                rec["side"],
                ref=f"{ra},{rb}",
            )

    # Out-of-board check (> 0.15 mm protrusion; connector overhang <= 4.0 mm is info)
    out_of_board_errors: list[dict[str, Any]] = []
    edge_connector_overhangs: list[dict[str, Any]] = []
    edge_clearance_warnings: list[dict[str, Any]] = []
    if outline_poly is not None:
        tol_poly = outline_poly.buffer(0.15)
        for info in comps_info.values():
            body = info["poly"]
            if not tol_poly.contains(body):
                outside = body.difference(outline_poly)
                if not outside.is_empty and float(outside.area) > 1e-4:
                    out_pts = _iter_geom_coords(outside)
                    if out_pts:
                        protrusion_mm = max(float(outline_poly.distance(Point(px, py))) for px, py in out_pts)
                    else:
                        protrusion_mm = 0.0
                    if protrusion_mm > 0.15:
                        oc = outside.centroid
                        if info["zone"] == "MOUNTING" and outline_poly.contains(Point(info["cx"], info["cy"])):
                            continue
                        rec = {
                            "ref": info["ref"],
                            "zone": info["zone"],
                            "side": info["side"],
                            "protrusion_mm": _r4(protrusion_mm),
                            "outside_area_mm2": _r4(outside.area),
                            "x": _r4(oc.x),
                            "y": _r4(oc.y),
                        }
                        if info["zone"] == "CONNECTOR" and protrusion_mm <= 4.0 and body.intersects(outline_poly):
                            edge_connector_overhangs.append(rec)
                            _add_finding(
                                "info",
                                "EDGE_CONNECTOR_OVERHANG",
                                f"Edge connector overhang: {info['ref']}",
                                f"Connector overhangs board outline by {rec['protrusion_mm']:.2f} mm (allowed <= 4.0 mm)",
                                rec["x"],
                                rec["y"],
                                info["side"],
                                ref=info["ref"],
                            )
                        else:
                            out_of_board_errors.append(rec)
                            _add_finding(
                                "error",
                                "OUT_OF_BOARD",
                                f"Out of board: {info['ref']}",
                                f"Component body extends {rec['protrusion_mm']:.2f} mm beyond board outline",
                                rec["x"],
                                rec["y"],
                                info["side"],
                                ref=info["ref"],
                            )
                        continue
            if edge_clearance_mm > 0 and info["zone"] not in ("CONNECTOR", "MOUNTING"):
                edist = float(body.distance(outline_poly.exterior))
                if edist < float(edge_clearance_mm) - 1e-6:
                    c_pt = body.centroid
                    edge_clearance_warnings.append(
                        {
                            "ref": info["ref"],
                            "side": info["side"],
                            "edge_dist_mm": _r4(edist),
                            "min_required_mm": _r4(edge_clearance_mm),
                            "x": _r4(c_pt.x),
                            "y": _r4(c_pt.y),
                        }
                    )
                    _add_finding(
                        "warning",
                        "EDGE_CLEARANCE",
                        f"Close to board edge: {info['ref']}",
                        f"Body is {edist:.2f} mm from outline (< {edge_clearance_mm:.2f} mm)",
                        c_pt.x,
                        c_pt.y,
                        info["side"],
                        ref=info["ref"],
                    )
    out_of_board_errors.sort(key=lambda r: (-r["protrusion_mm"], r["ref"]))

    # Mounting hole screw-head keepout intrusions (both sides for TH/NPTH, same-side for SMD nuts)
    mounting_holes = _collect_mounting_holes(board_norm, comps_info, pads_by_ref, hole_head_diameter_mm)
    mounting_hole_intrusions: list[dict[str, Any]] = []
    for hole in mounting_holes:
        hpoly = hole["poly"]
        for ref_i in sorted(comps_info.keys()):
            info = comps_info[ref_i]
            if info["zone"] == "MOUNTING" or info["ref"] == hole["ref"]:
                continue
            if not hole.get("is_th_keepout", True) and hole.get("side") in ("TOP", "BOT") and info["side"] != hole["side"]:
                continue
            if not info["poly"].intersects(hpoly):
                continue
            inter = info["poly"].intersection(hpoly)
            area = float(inter.area) if not inter.is_empty else 0.0
            if area <= 0.01:
                continue
            ic = inter.centroid
            rec = {
                "hole_ref": hole["ref"],
                "ref": info["ref"],
                "side": info["side"],
                "drill_mm": _r4(hole["drill_mm"]),
                "keepout_diameter_mm": _r4(hole["keepout_d"]),
                "overlap_mm2": _r4(area),
                "center_dist_mm": _r4(math.hypot(info["cx"] - hole["x"], info["cy"] - hole["y"])),
                "x": _r4(ic.x),
                "y": _r4(ic.y),
            }
            mounting_hole_intrusions.append(rec)
            _add_finding(
                "error",
                "MOUNTING_HOLE_INTRUSION",
                f"Screw-head keepout intrusion: {info['ref']} vs {hole['ref']}",
                f"Body intrudes Ø{rec['keepout_diameter_mm']:.1f} mm keepout around {hole['ref']} ({rec['overlap_mm2']:.3f} mm^2)",
                rec["x"],
                rec["y"],
                info["side"],
                ref=info["ref"],
            )
    mounting_hole_intrusions.sort(key=lambda r: (-r["overlap_mm2"], r["hole_ref"], r["ref"]))

    # Fastener envelope audit (head-to-head overlap, board-edge protrusion, connector clearance)
    fastener_envelope = _compute_fastener_envelope(mounting_holes, comps_info, outline_poly)
    for ov in fastener_envelope["head_overlaps"]:
        _add_finding(
            "warning",
            "FASTENER_ENVELOPE",
            f"Fastener head overlap: {ov['ref_a']} & {ov['ref_b']}",
            f"Same-side ({ov['side']}) fastener heads overlap by {ov['overlap_mm']:.2f} mm (center dist {ov['center_dist_mm']:.2f} mm < sum radii {ov['sum_radii_mm']:.2f} mm)",
            ov["x"],
            ov["y"],
            ov["side"],
            ref=f"{ov['ref_a']},{ov['ref_b']}",
        )
    for pr in fastener_envelope["head_protrusions"]:
        _add_finding(
            "warning",
            "FASTENER_ENVELOPE",
            f"Fastener head overhangs board: {pr['ref']}",
            f"Ø{pr['head_dia_mm']:.1f} mm fastener head protrudes {pr['protrusion_mm']:.2f} mm past board outline",
            pr["x"],
            pr["y"],
            pr["side"],
            ref=pr["ref"],
        )
    for cc in fastener_envelope["connector_clearances"]:
        _add_finding(
            "warning",
            "FASTENER_ENVELOPE",
            f"Fastener close to connector: {cc['fastener_ref']} vs {cc['connector_ref']}",
            f"Fastener head clearance to {cc['connector_ref']} is {cc['gap_mm']:.2f} mm (< {cc['min_required_mm']:.2f} mm)",
            cc["x"],
            cc["y"],
            cc["side"],
            ref=f"{cc['fastener_ref']},{cc['connector_ref']}",
        )

    # Component keepout & internal board cutout intrusions
    keepout_polys_render: list[dict[str, Any]] = []
    cutout_polys_render: list[Polygon] = []
    keepout_intrusions: list[dict[str, Any]] = []

    for ko_idx, ko in enumerate(board.get("keepouts") or []):
        if not isinstance(ko, dict):
            continue
        ko_poly = _poly_from_spec(ko.get("poly") or ko.get("pts"))
        if ko_poly is None:
            continue
        ko_id = str(ko.get("id") or f"ko_{ko_idx}")
        ko_layer = str(ko.get("layer") or "MULTI").upper()
        p_types = {str(x).upper() for x in (ko.get("prohibit_types") or []) if str(x).strip()}
        is_comp_keepout = (
            not p_types
            or bool(p_types & {"COMPONENT", "COMPONENTS", "ALL", "PART", "PLACE", "PLACEMENT", "KEEPOUT"})
            or "COMPONENT" in ko_layer
        )
        if not is_comp_keepout:
            continue
        if any(tok in ko_layer for tok in ("COMPONENT", "ALL", "MULTI", "*")):
            target_sides = {"TOP", "BOT"}
        elif "TOP" in ko_layer and "BOT" not in ko_layer:
            target_sides = {"TOP"}
        elif "BOT" in ko_layer and "TOP" not in ko_layer:
            target_sides = {"BOT"}
        else:
            # Ignore inner-copper-only layers unless explicitly prohibited for components
            if not (p_types & {"COMPONENT", "COMPONENTS", "ALL", "PART", "PLACE", "PLACEMENT"}):
                continue
            target_sides = {"TOP", "BOT"}

        keepout_polys_render.append({"id": ko_id, "layer": ko_layer, "poly": ko_poly})
        for info in comps_info.values():
            if info["zone"] == "MOUNTING" or info["side"] not in target_sides:
                continue
            if not info["poly"].intersects(ko_poly):
                continue
            inter = info["poly"].intersection(ko_poly)
            area = float(inter.area) if not inter.is_empty else 0.0
            if area <= 0.01:
                continue
            ic = inter.centroid
            rec = {
                "kind": "KEEPOUT_INTRUSION",
                "keepout_id": ko_id,
                "keepout_layer": ko_layer,
                "ref": info["ref"],
                "side": info["side"],
                "overlap_mm2": _r4(area),
                "x": _r4(ic.x),
                "y": _r4(ic.y),
            }
            keepout_intrusions.append(rec)
            _add_finding(
                "error",
                "KEEPOUT_INTRUSION",
                f"Keepout intrusion: {info['ref']} in {ko_id}",
                f"Component body intrudes {ko_layer} keepout ({rec['overlap_mm2']:.3f} mm^2)",
                rec["x"],
                rec["y"],
                info["side"],
                ref=info["ref"],
            )

    for c_idx, raw_cut in enumerate(board.get("cutouts") or []):
        cpoly = _poly_from_spec(raw_cut)
        if cpoly is None:
            continue
        cutout_polys_render.append(cpoly)
        cut_id = f"cutout_{c_idx}"
        for info in comps_info.values():
            if info["zone"] == "MOUNTING":
                continue
            if not info["poly"].intersects(cpoly):
                continue
            inter = info["poly"].intersection(cpoly)
            area = float(inter.area) if not inter.is_empty else 0.0
            if area <= 0.01:
                continue
            ic = inter.centroid
            rec = {
                "kind": "CUTOUT_INTRUSION",
                "keepout_id": cut_id,
                "keepout_layer": "CUTOUT",
                "ref": info["ref"],
                "side": info["side"],
                "overlap_mm2": _r4(area),
                "x": _r4(ic.x),
                "y": _r4(ic.y),
            }
            keepout_intrusions.append(rec)
            _add_finding(
                "error",
                "CUTOUT_INTRUSION",
                f"Cutout intrusion: {info['ref']} over {cut_id}",
                f"Component body overlaps internal board cutout ({rec['overlap_mm2']:.3f} mm^2)",
                rec["x"],
                rec["y"],
                info["side"],
                ref=info["ref"],
            )

    hard_collision_total = (
        len(body_overlaps)
        + len(body_3d_overlaps)
        + len(out_of_board_errors)
        + len(mounting_hole_intrusions)
        + len(keepout_intrusions)
    )
    hard_gate_passed = hard_collision_total == 0

    mechanical = {
        "body_overlaps": body_overlaps,
        "body_3d_overlaps": body_3d_overlaps,
        "out_of_board": out_of_board_errors,
        "edge_connector_overhangs": edge_connector_overhangs,
        "edge_clearance_warnings": edge_clearance_warnings,
        "mounting_hole_intrusions": mounting_hole_intrusions,
        "fastener_envelope": fastener_envelope,
        "keepout_intrusions": keepout_intrusions,
        "skipped_dnp_refs": skipped_dnp_refs,
        "hard_collision_total": hard_collision_total,
        "hard_gate_passed": hard_gate_passed,
    }

    # ------------------------------------------------------------------
    # Dimension 2: Routability Metrics
    # ------------------------------------------------------------------
    routability, mst_edges, tight_gap_pairs, diff_nets = _compute_routability(
        board_norm,
        all_pads,
        active_refs,
        comps_info,
        outline_poly,
        min_courtyard_gap_mm,
        density_target_pct,
        overlapping_pairs,
    )
    for tg in tight_gap_pairs:
        _add_finding(
            "warning",
            "TIGHT_GAP",
            f"Tight gap: {tg['ref_a']} & {tg['ref_b']}",
            f"Rework gap {tg['gap_mm']:.3f} mm < {tg['min_required_mm']:.3f} mm on {tg['side']}",
            tg["x"],
            tg["y"],
            tg["side"],
            ref=f"{tg['ref_a']},{tg['ref_b']}",
        )

    # ------------------------------------------------------------------
    # Dimension 3: Hardware Engineering Partitioning
    # ------------------------------------------------------------------
    engineering = _compute_engineering(
        comps_info,
        pads_by_ref,
        all_pads,
        diff_nets,
        outline_poly,
        body_db,
        pl,
        decap_max_mm,
        xtal_max_mm,
        rf_noise_min_mm,
        sw_ic_ind_pwr_nets=sw_ic_ind_pwr_nets,
        async_boost_rectifiers=async_boost_rectifiers,
        npth_holes=board.get("npth_holes") or [],
    )
    for dv in engineering["decap_violations"]:
        info = comps_info.get(dv["ref"])
        _add_finding(
            "warning",
            "DECAP_TOO_FAR",
            f"Decap far from IC: {dv['ref']} ({dv['rail']})",
            f"{dv['dist_mm']:.2f} mm from nearest {dv['nearest_ic']} pad (> {dv['limit_mm']:.2f} mm)",
            dv["x"],
            dv["y"],
            info["side"] if info else "TOP",
            ref=dv["ref"],
            net=dv["rail"],
        )
    for cd in engineering["clock_details"]:
        if not cd["within_limit"] and cd["dist_to_ic_mm"] is not None:
            info = comps_info.get(cd["ref"])
            _add_finding(
                "warning",
                "CLOCK_TOO_FAR",
                f"Clock far from IC: {cd['ref']}",
                f"{cd['dist_to_ic_mm']:.2f} mm from {cd['nearest_ic']} (> {cd['limit_mm']:.2f} mm)",
                info["cx"] if info else 0.0,
                info["cy"] if info else 0.0,
                info["side"] if info else "TOP",
                ref=cd["ref"],
                net=",".join(cd["shared_nets"][:3]),
            )
    for iv in engineering["isolation_violations"]:
        info = comps_info.get(iv["sens_ref"])
        _add_finding(
            "warning",
            "RF_POWER_ISOLATION",
            f"Isolation violation: {iv['sens_ref']} vs {iv['power_ref']}",
            f"{iv['sens_zone']} part is {iv['dist_mm']:.2f} mm from switching power (< {iv['min_required_mm']:.2f} mm)",
            iv["x"],
            iv["y"],
            info["side"] if info else "TOP",
            ref=f"{iv['sens_ref']},{iv['power_ref']}",
        )

    shadow = engineering["connector_backside_shadow"]
    for sv in shadow["active_violations"]:
        th_note = (
            f", min dist to TH slot {sv['min_th_dist_mm']:.2f} mm"
            if sv["min_th_dist_mm"] is not None
            else ""
        )
        _add_finding(
            "warning",
            "CONNECTOR_BACKSIDE_SHADOW",
            f"Active part under connector shadow: {sv['ref']} under {sv['connector_ref']}",
            f"{sv['side']} active part ({sv['zone']}) overlaps {sv['overlap_ratio'] * 100:.1f}% ({sv['overlap_mm2']:.2f} mm^2) beneath {sv['connector_side']} connector {sv['connector_ref']}{th_note}",
            sv["x"],
            sv["y"],
            sv["side"],
            ref=f"{sv['ref']},{sv['connector_ref']}",
        )
    for tv in shadow["th_clearance_violations"]:
        _add_finding(
            "warning",
            "CONNECTOR_BACKSIDE_SHADOW",
            f"Backside part too close to connector TH slot: {tv['ref']} under {tv['connector_ref']}",
            f"{tv['side']} part {tv['ref']} is {tv['min_th_dist_mm']:.2f} mm from {tv['connector_ref']} TH mounting slot (< {tv['min_required_mm']:.2f} mm)",
            tv["x"],
            tv["y"],
            tv["side"],
            ref=f"{tv['ref']},{tv['connector_ref']}",
        )
    for ds in shadow["dense_shadow_violations"]:
        _add_finding(
            "warning",
            "CONNECTOR_BACKSIDE_SHADOW",
            f"Dense component cluster under connector: {ds['connector_ref']}",
            f"{ds['shadow_comp_count']} opposite-side parts cover {ds['shadow_area_ratio'] * 100:.1f}% ({ds['shadow_area_mm2']:.2f} mm^2) of {ds['connector_ref']} backside projection",
            ds["x"],
            ds["y"],
            "BOT" if ds["connector_side"] == "TOP" else "TOP",
            ref=ds["connector_ref"],
        )

    tp_stubs = engineering["fixed_tp_stubs"]
    for tpv in tp_stubs["violations"]:
        speed_lbl = "high-speed/diff" if tpv["is_high_speed"] else "signal/power"
        _add_finding(
            "warning",
            "FIXED_TP_STUB",
            f"Long fixed TP stub: {tpv['tp_id']} ({tpv['net']})",
            f"Fixed {speed_lbl} test point {tpv['tp_id']} is {tpv['stub_mm']:.2f} mm from nearest active pad {tpv['nearest_ref']}.{tpv['nearest_pin']} (> {tpv['limit_mm']:.1f} mm)",
            tpv["x"],
            tpv["y"],
            tpv["side"],
            ref=tpv["tp_id"],
            net=tpv["net"],
        )

    balance = engineering["board_balance"]
    if balance["imbalanced"]:
        bc_pt = balance["weighted_centroid_mm"] or balance["board_center_mm"]
        _add_finding(
            "warning",
            "BOARD_BALANCE",
            f"Severe board imbalance with double-sided stacking ({balance['max_empty_band_frac'] * 100:.1f}% empty)",
            f"Largest contiguous empty {balance['empty_band_axis'] or ''} band is {balance['max_empty_band_frac'] * 100:.1f}% while {balance['opposite_side_overlap_count']} opposite-side overlaps ({balance['active_opposite_overlap_count']} active/LED) exist; centroid offset {balance['centroid_offset_mm']:.2f} mm",
            bc_pt[0],
            bc_pt[1],
            "TOP",
        )

    # New local-bypass, per-IC power-pin decap, XTAL crossing/load-cap, display, rotary, RF, domain findings
    for lbv in engineering["local_bypass_caps"]["violations"]:
        info = comps_info.get(lbv["ref"])
        _add_finding(
            "warning",
            "LOCAL_BYPASS_CAP_FAR",
            f"Local bypass/VREG cap far from IC: {lbv['ref']} ({lbv['net']})",
            f"{lbv['dist_mm']:.2f} mm from {lbv['nearest_ic']}.{lbv['nearest_pin']} (> {lbv['limit_mm']:.2f} mm)",
            lbv["x"],
            lbv["y"],
            info["side"] if info else "TOP",
            ref=lbv["ref"],
            net=lbv["net"],
        )
    for icv in engineering["ic_power_pin_decap"]["violations"]:
        info = comps_info.get(icv["ic_ref"])
        _add_finding(
            "warning",
            "IC_POWER_PIN_DECAP_FAR",
            f"IC power pin far from decoupling cap: {icv['ic_ref']}.{icv['pin']} ({icv['rail']})",
            f"Nearest same-net decap {icv['nearest_decap']} is {icv['dist_mm']:.2f} mm away (> {icv['limit_mm']:.2f} mm)",
            icv["x"],
            icv["y"],
            info["side"] if info else "TOP",
            ref=icv["ic_ref"],
            net=icv["rail"],
        )
    for cd in engineering["clock_details"]:
        if cd.get("pair_crossing"):
            info = comps_info.get(cd["ref"])
            _add_finding(
                "high",
                "XTAL_PAIR_CROSSING",
                f"Crystal pair X-crossover: {cd['ref']} <-> {cd['nearest_ic']}",
                f"Clock pair segments ({', '.join(cd['crossing_nets'])}) cross between {cd['ref']} and {cd['nearest_ic']}",
                info["cx"] if info else 0.0,
                info["cy"] if info else 0.0,
                info["side"] if info else "TOP",
                ref=cd["ref"],
                net=",".join(cd["crossing_nets"]),
            )
    for lcv in engineering["load_cap_violations"]:
        info = comps_info.get(lcv["cap_ref"])
        _add_finding(
            "warning",
            "XTAL_LOAD_CAP_FAR",
            f"Crystal load cap far from {lcv['xtal_ref']}: {lcv['cap_ref']} ({lcv['net']})",
            f"{lcv['dist_mm']:.2f} mm from {lcv['xtal_ref']} pad (> {lcv['limit_mm']:.2f} mm)",
            lcv["x"],
            lcv["y"],
            info["side"] if info else "TOP",
            ref=lcv["cap_ref"],
            net=lcv["net"],
        )
    for doc in engineering["display_envelopes"]["occlusions"]:
        d_desc = "; ".join(
            f"{d['direction']}: overhang {d['overhang_mm']:.2f} mm, blockers={d['blockers']}"
            for d in doc["directions"]
        )
        _add_finding(
            "high",
            "DISPLAY_ENVELOPE_OCCLUSION",
            f"Display fold envelope occluded or overhangs: {doc['ref']}",
            f"Neither fold direction fits cleanly inside board without blocking switches/TH/tall parts ({d_desc})",
            doc["x"],
            doc["y"],
            doc["side"],
            ref=doc["ref"],
        )
    for dti in engineering["display_envelopes"].get("th_intrusions", []):
        _add_finding(
            "high",
            "DISPLAY_ENVELOPE_TH_INTRUSION",
            f"Through-hole pad inside display mounting envelope: {dti['intruder_ref']} under {dti['display_ref']}",
            f"{dti['pin_count']} TH pad(s) ({','.join(dti['pins'])}) of {dti['intruder_ref']} ({dti['intruder_side']}) lie inside {dti['display_ref']} mounting-hole envelope {dti['envelope_bounds_mm']}",
            dti["x"],
            dti["y"],
            dti["intruder_side"],
            ref=f"{dti['display_ref']},{dti['intruder_ref']}",
        )
    rot_enc = engineering["rotary_encoders"]
    for rc_col in rot_enc["pitch_collisions"]:
        _add_finding(
            "high",
            "ROTARY_KNOB_COLLISION",
            f"Rotary knob collision: {rc_col['ref_a']} & {rc_col['ref_b']}",
            f"Center-to-center pitch {rc_col['pitch_mm']:.2f} mm < 20.00 mm (knob interference)",
            rc_col["x"],
            rc_col["y"],
            rc_col["side"],
            ref=f"{rc_col['ref_a']},{rc_col['ref_b']}",
        )
    for rc_t in rot_enc["pitch_tight"]:
        _add_finding(
            "medium",
            "ROTARY_KNOB_PITCH_TIGHT",
            f"Tight rotary knob pitch: {rc_t['ref_a']} & {rc_t['ref_b']}",
            f"Center-to-center pitch {rc_t['pitch_mm']:.2f} mm in [20.00, 24.00) mm",
            rc_t["x"],
            rc_t["y"],
            rc_t["side"],
            ref=f"{rc_t['ref_a']},{rc_t['ref_b']}",
        )
    for rc_f in rot_enc["rc_far"]:
        _add_finding(
            "warning",
            "ENCODER_RC_FAR",
            f"Encoder RC passive stranded: {rc_f['passive_ref']} -> {rc_f['encoder_ref']} ({rc_f['net']})",
            f"{rc_f['dist_mm']:.2f} mm from {rc_f['encoder_ref']} signal pad (> {rc_f['limit_mm']:.2f} mm)",
            rc_f["x"],
            rc_f["y"],
            rc_f["side"],
            ref=f"{rc_f['passive_ref']},{rc_f['encoder_ref']}",
            net=rc_f["net"],
        )
    rf_con = engineering["rf_connectors"]
    for rp in rf_con["pitch_tight"]:
        _add_finding(
            "warning",
            "RF_CONNECTOR_PITCH_TIGHT",
            f"Tight co-edge RF connector pitch: {rp['ref_a']} & {rp['ref_b']}",
            f"Adjacent {rp['edge']}-edge pitch {rp['pitch_mm']:.2f} mm < {rp['min_required_mm']:.2f} mm",
            rp["x"],
            rp["y"],
            rp["side"],
            ref=f"{rp['ref_a']},{rp['ref_b']}",
        )
    for ri in rf_con["inward_violations"]:
        mode_lbl = "sideways" if ri.get("sideways_detected") else "inward/misoriented"
        _add_finding(
            "high",
            "RF_CONNECTOR_INWARD",
            f"RF connector {mode_lbl}: {ri['ref']}",
            f"Launch axis ({ri['orientation_source']}) misaligned against {ri['nearest_edge']} edge (dot={ri['outward_dot']:.2f} < {ri['min_required_dot']:.2f})",
            ri["x"],
            ri["y"],
            ri["side"],
            ref=ri["ref"],
        )
    for ru in rf_con.get("unknown_orientations", []):
        _add_finding(
            "info",
            "CONNECTOR_ORIENTATION_UNKNOWN",
            f"Board-edge RF connector orientation unknown: {ru['ref']}",
            f"No signed mating vector metadata ({ru['orientation_source']}, {ru['reason']}) near {ru['nearest_edge']} edge ({ru['edge_dist_mm']:.2f} mm)",
            ru["x"],
            ru["y"],
            ru["side"],
            ref=ru["ref"],
        )
    edge_ori = engineering["edge_connectors_orientation"]
    for em in edge_ori.get("misoriented", []):
        _add_finding(
            "high",
            "CONNECTOR_MISORIENTED",
            f"Side-entry connector misoriented: {em['ref']}",
            f"Mating axis ({em['orientation_source']}) misaligned against {em['nearest_edge']} edge (dot={em['outward_dot']:.2f} < {em['min_required_dot']:.2f})",
            em["x"],
            em["y"],
            em["side"],
            ref=em["ref"],
        )

    # Pre-freeze Phase 1 fab clearance gate (pad-to-edge & mounting-hole mask overlap)
    pre_freeze_fab = _compute_pre_freeze_fab_clearance(
        board_norm, comps_info, pads_by_ref, all_pads, outline_poly
    )
    engineering["pre_freeze_fab"] = pre_freeze_fab
    for pev in pre_freeze_fab["pad_edge_violations"]:
        _add_finding(
            pev["severity"],
            "PAD_EDGE_CLEARANCE_TIGHT",
            f"Tight pad-to-edge clearance: {pev['pad_id']}",
            f"Pad {pev['pad_id']} ({pev['net']}) is {pev['dist_mm']:.4f} mm from board outline (< {pev['required_mm']:.2f} mm)",
            pev["x"],
            pev["y"],
            pev["side"],
            ref=pev["ref"],
            net=pev["net"],
        )
    for mhv in pre_freeze_fab["mounting_mask_violations"]:
        _add_finding(
            mhv["severity"],
            "MOUNTING_PAD_MASK_OVERLAP",
            f"Mounting-hole solder-mask clearance: {mhv['pad_id']} vs {mhv['mounting_pad_id']}",
            f"Mask-ring gap {mhv['mask_edge_gap_mm']:.4f} mm (copper gap {mhv['copper_gap_mm']:.4f} mm) < {mhv['required_mm']:.2f} mm on {mhv['layer']}",
            mhv["x"],
            mhv["y"],
            mhv["layer"],
            ref=mhv["ref"],
            net=mhv["net"],
        )

    # Placement-to-routing fine-pitch IC escape corridor congestion pre-check
    escape_congestion = _compute_escape_congestion(
        comps_info, pads_by_ref, mst_edges, outline_poly
    )
    engineering["escape_congestion"] = escape_congestion
    for ec in escape_congestion["violations"]:
        _add_finding(
            "warning",
            "IC_ESCAPE_CONGESTED",
            f"Fine-pitch IC escape congested: {ec['ref']}",
            f"{ec['crowded_sides']}/4 sides crowded (< {escape_congestion['neighbor_margin_mm']:.2f} mm: {ec['crowded_side_labels']}), local crossings={ec['local_ratsnest_crossings']} (density={ec['local_crossing_density']:.2f})",
            ec["x"],
            ec["y"],
            ec["side"],
            ref=ec["ref"],
        )

    # Fine-pitch IC opposite-side passive choking & TH pad backside solder-fillet clearance
    fine_pitch_bot_choke = _compute_fine_pitch_bot_choke(
        comps_info, pads_by_ref, escape_congestion
    )
    engineering["fine_pitch_bot_choke"] = fine_pitch_bot_choke
    for fc in fine_pitch_bot_choke["violations"]:
        _add_finding(
            "high",
            "FINE_PITCH_IC_BOT_CHOKE",
            f"Fine-pitch IC choked on opposite side: {fc['ref']}",
            f"{fc['ic_bot_overlap_count']} opposite-side parts in 2.0 mm halo ({fc['ic_body_bot_overlap_count']} under body, halo coverage {fc['halo_coverage_ratio'] * 100:.1f}%), local crossings={fc['local_ratsnest_crossings']}",
            fc["x"],
            fc["y"],
            fc["side"],
            ref=fc["ref"],
        )

    th_backside_clearance = _compute_th_backside_clearance(comps_info, all_pads)
    engineering["th_backside_clearance"] = th_backside_clearance
    for tbv in th_backside_clearance["violations"]:
        _add_finding(
            tbv["severity"],
            "TH_BACKSIDE_PAD_OVERLAP",
            f"TH backside solder-fillet clearance tight: {tbv['th_ref']}.{tbv['th_pin']} vs {tbv['smd_ref']}.{tbv['smd_pin']}",
            f"Opposite-side SMD pad ({tbv['smd_side']}) is {tbv['gap_mm']:.4f} mm from Ø{tbv['th_drill_mm']:.2f} mm TH pad (< {tbv['required_mm']:.2f} mm)",
            tbv["x"],
            tbv["y"],
            tbv["smd_side"],
            ref=f"{tbv['th_ref']},{tbv['smd_ref']}",
        )

    # Graph-partitioned galvanic isolation moat clearance (zero hardcoded net names)
    galvanic_isolation_moat = _compute_galvanic_isolation_moat(
        comps_info, pads_by_ref, all_pads
    )
    engineering["galvanic_isolation_moat"] = galvanic_isolation_moat
    for mv in galvanic_isolation_moat["violations"]:
        _add_finding(
            mv["severity"],
            "GALVANIC_ISOLATION_MOAT_TIGHT",
            f"Galvanic isolation moat tight: {mv['ref_a']}.{mv['pin_a']} ({mv['net_a']}) <-> {mv['ref_b']}.{mv['pin_b']} ({mv['net_b']})",
            f"Same-layer ({mv['layer']}) cross-barrier pad gap {mv['gap_mm']:.4f} mm < {mv['required_mm']:.2f} mm (barriers={mv['barrier_refs']})",
            mv["x"],
            mv["y"],
            mv["layer"],
            ref=f"{mv['ref_a']},{mv['ref_b']}",
            net=f"{mv['net_a']},{mv['net_b']}",
        )

    dom = engineering["domain_boundary"]
    for sb in dom["stranded_bridges"]:
        info = comps_info.get(sb["ref"])
        _add_finding(
            "high",
            "DOMAIN_BRIDGE_STRANDED",
            f"Domain bridge stranded from analog hull: {sb['ref']} ({'/'.join(sb['nets'])})",
            f"Bridge component sits {sb['dist_to_analog_hull_mm']:.2f} mm from analog domain hull (> {sb['limit_mm']:.2f} mm)",
            sb["x"],
            sb["y"],
            info["side"] if info else "TOP",
            ref=sb["ref"],
            net=",".join(sb["nets"]),
        )

    # ------------------------------------------------------------------
    # Composite Score (0 - 100)
    # ------------------------------------------------------------------
    score = 100.0
    score -= min(60.0, 15.0 * hard_collision_total)
    score -= min(10.0, 1.0 * len(tight_gap_pairs))
    if routability["max_side_density_pct"] > density_target_pct:
        score -= min(10.0, (routability["max_side_density_pct"] - density_target_pct) * 0.5)
    if engineering["decap_total"] > 0:
        score -= 10.0 * (1.0 - engineering["decap_within_limit"] / engineering["decap_total"])
    if engineering["clock_total"] > 0:
        score -= 8.0 * (1.0 - engineering["clock_within_limit"] / engineering["clock_total"])
    if not engineering["isolation_ok"]:
        score -= min(8.0, 4.0 * len(engineering["isolation_violations"]))
    if engineering["edge_connectors_total"] > 0:
        score -= 6.0 * (1.0 - engineering["edge_aligned_count"] / engineering["edge_connectors_total"])
        score -= min(4.0, 2.0 * engineering["corridor_blocked_count"])
    pf_score = engineering["power_flow_score"]
    if pf_score is not None and pf_score < 0.5:
        score -= (0.5 - pf_score) * 8.0
    if routability["ratsnest_crossings"] > 0 and routability["multipin_net_count"] > 0:
        cross_ratio = routability["ratsnest_crossings"] / routability["multipin_net_count"]
        score -= min(16.0, cross_ratio * 3.5)
    # New V2 blind-spot penalties
    score -= min(18.0, 6.0 * len(shadow["active_violations"]))
    score -= min(6.0, 2.0 * len(shadow["th_clearance_violations"]))
    score -= min(8.0, 4.0 * len(shadow["dense_shadow_violations"]))
    tp_pen = sum(5.0 if v["is_high_speed"] else 2.5 for v in tp_stubs["violations"])
    score -= min(15.0, tp_pen)
    if balance["imbalanced"]:
        score -= min(10.0, 6.0 + 0.5 * max(0, balance["opposite_side_overlap_count"] - 2))
    fe_pen = (
        3.0 * len(fastener_envelope["head_overlaps"])
        + 2.0 * len(fastener_envelope["head_protrusions"])
        + 2.0 * len(fastener_envelope["connector_clearances"])
    )
    score -= min(10.0, fe_pen)
    # Additional mixed-signal / HMI / crystal / domain-boundary penalties
    score -= min(6.0, 2.0 * engineering["local_bypass_caps"]["far_count"])
    score -= min(8.0, 2.0 * engineering["ic_power_pin_decap"]["far_rail_count"])
    score -= min(12.0, 6.0 * engineering["clock_crossings"])
    score -= min(6.0, 1.5 * engineering["load_cap_far_count"])
    score -= min(16.0, 8.0 * engineering["display_envelopes"]["occlusion_count"])
    score -= min(16.0, 8.0 * engineering["display_envelopes"].get("th_intrusion_count", 0))
    score -= min(16.0, 8.0 * rot_enc["pitch_collision_count"])
    score -= min(6.0, 3.0 * rot_enc["pitch_tight_count"])
    score -= min(8.0, 1.0 * rot_enc["rc_far_count"])
    score -= min(6.0, 3.0 * rf_con["pitch_tight_count"])
    score -= min(10.0, 5.0 * rf_con["inward_count"])
    # CONNECTOR_ORIENTATION_UNKNOWN is diagnostic INFO only (0 score penalty)
    score -= min(10.0, 5.0 * edge_ori.get("misoriented_count", 0))
    score -= min(12.0, 3.0 * pre_freeze_fab["pad_edge_high_count"])
    score -= min(3.0, 0.5 * pre_freeze_fab["pad_edge_medium_count"])
    score -= min(16.0, 4.0 * pre_freeze_fab["mounting_mask_high_count"])
    score -= min(2.0, 0.5 * pre_freeze_fab["mounting_mask_medium_count"])
    score -= min(8.0, 2.0 * escape_congestion["congested_count"])
    score -= min(16.0, 8.0 * fine_pitch_bot_choke["choke_count"])
    score -= min(12.0, 4.0 * th_backside_clearance["high_count"])
    score -= min(4.0, 1.0 * th_backside_clearance["medium_count"])
    score -= min(20.0, 10.0 * galvanic_isolation_moat["high_count"])
    score -= min(6.0, 2.0 * galvanic_isolation_moat["medium_count"])
    score -= min(12.0, 6.0 * dom["stranded_count"])
    score_100 = round(max(0.0, min(100.0, score)), 2)

    # ------------------------------------------------------------------
    # Dimension 4: Reference Comparison (optional, DNP-aligned)
    # ------------------------------------------------------------------
    vs_reference: dict[str, Any] | None = None
    if ref_board is not None:
        ref_rep, ref_ctx = _audit_placement_core(
            ref_board,
            placements=None,
            ref_board=None,
            body_db=body_db,
            min_courtyard_gap_mm=min_courtyard_gap_mm,
            edge_clearance_mm=edge_clearance_mm,
            hole_head_diameter_mm=hole_head_diameter_mm,
            decap_max_mm=decap_max_mm,
            xtal_max_mm=xtal_max_mm,
            rf_noise_min_mm=rf_noise_min_mm,
            density_target_pct=density_target_pct,
        )

        def _ratio(cur_v: float, ref_v: float) -> float | None:
            if ref_v > 1e-6:
                return _r4(cur_v / ref_v)
            if cur_v <= 1e-6:
                return 1.0
            return None

        r_rout = ref_rep["routability"]
        r_eng = ref_rep["engineering"]
        r_mech = ref_rep["mechanical"]
        decap_delta = None
        if engineering["decap_avg_mm"] is not None and r_eng["decap_avg_mm"] is not None:
            decap_delta = _r4(engineering["decap_avg_mm"] - r_eng["decap_avg_mm"])

        ref_comps_raw = _board_comps(ref_board)
        ref_active_refs = set(ref_ctx["comps_info"].keys())
        ref_all_non_free = {str(r) for r in ref_comps_raw.keys() if not str(r).startswith("_")}
        cand_all_non_free = {str(r) for r in comps_raw.keys() if not str(r).startswith("_")}

        matched_active_refs = active_refs & ref_active_refs
        all_shared_refs = cand_all_non_free & ref_all_non_free
        dnp_mismatch_count = len(active_refs ^ ref_active_refs)
        combined_diff_nets = diff_nets | set(ref_ctx.get("diff_nets") or ())

        def _aligned_block(target_refs: set[str]) -> dict[str, Any]:
            cb, cw, cm, cc, _ = _compute_net_hpwl_and_crossings(all_pads, target_refs, combined_diff_nets)
            rb, rw, rm, rc, _ = _compute_net_hpwl_and_crossings(ref_ctx["all_pads"], target_refs, combined_diff_nets)
            c_tot = cb["diff_pair"] + cb["clock"] + cb["analog"] + cb["power"] + cb["signal"]
            r_tot = rb["diff_pair"] + rb["clock"] + rb["analog"] + rb["power"] + rb["signal"]
            return {
                "component_count": len(target_refs),
                "cand_multipin_net_count": cm,
                "ref_multipin_net_count": rm,
                "cand_hpwl_mm": _r4(c_tot),
                "ref_hpwl_mm": _r4(r_tot),
                "hpwl_ratio": _ratio(c_tot, r_tot),
                "cand_weighted_hpwl_mm": _r4(cw),
                "ref_weighted_hpwl_mm": _r4(rw),
                "weighted_hpwl_ratio": _ratio(cw, rw),
                "cand_crossings": cc,
                "ref_crossings": rc,
                "crossings_ratio": _ratio(float(cc), float(rc)),
            }

        matched_active_cmp = _aligned_block(matched_active_refs)
        all_components_cmp = _aligned_block(all_shared_refs)

        if matched_active_refs:
            top_hpwl_ratio = matched_active_cmp["hpwl_ratio"]
            top_whpwl_ratio = matched_active_cmp["weighted_hpwl_ratio"]
            top_cross_ratio = matched_active_cmp["crossings_ratio"]
        else:
            top_hpwl_ratio = _ratio(routability["total_hpwl_mm"], r_rout["total_hpwl_mm"])
            top_whpwl_ratio = _ratio(routability["weighted_hpwl_mm"], r_rout["weighted_hpwl_mm"])
            top_cross_ratio = _ratio(float(routability["ratsnest_crossings"]), float(r_rout["ratsnest_crossings"]))

        vs_reference = {
            "dnp_aligned": True,
            "dnp_mismatch_count": dnp_mismatch_count,
            "hpwl_ratio_vs_ref": top_hpwl_ratio,
            "weighted_hpwl_ratio_vs_ref": top_whpwl_ratio,
            "crossings_ratio_vs_ref": top_cross_ratio,
            "matched_active": matched_active_cmp,
            "all_components": all_components_cmp,
            "decap_avg_delta_mm": decap_delta,
            "density_delta_pct": round(routability["max_side_density_pct"] - r_rout["max_side_density_pct"], 2),
            "hard_collision_delta": hard_collision_total - r_mech["hard_collision_total"],
            "score_delta": round(score_100 - ref_rep["score_100"], 2),
            "ref_summary": {
                "score_100": ref_rep["score_100"],
                "hard_gate_passed": ref_rep["hard_gate_passed"],
                "hard_collision_total": r_mech["hard_collision_total"],
                "total_hpwl_mm": r_rout["total_hpwl_mm"],
                "weighted_hpwl_mm": r_rout["weighted_hpwl_mm"],
                "ratsnest_crossings": r_rout["ratsnest_crossings"],
                "max_side_density_pct": r_rout["max_side_density_pct"],
                "decap_within_limit": r_eng["decap_within_limit"],
                "decap_total": r_eng["decap_total"],
                "decap_avg_mm": r_eng["decap_avg_mm"],
            },
        }

    report: dict[str, Any] = {
        "hard_gate_passed": hard_gate_passed,
        "score_100": score_100,
        "component_count": len(comps_info),
        "skipped_dnp_count": len(skipped_dnp_refs),
        "mechanical": mechanical,
        "routability": routability,
        "engineering": engineering,
        "vs_reference": vs_reference,
        "findings": findings,
        "zones": zones,
    }
    ctx = {
        "outline_poly": outline_poly,
        "comps_info": comps_info,
        "mounting_holes": mounting_holes,
        "keepouts": keepout_polys_render,
        "cutouts": cutout_polys_render,
        "mst_edges": mst_edges,
        "tight_gap_pairs": tight_gap_pairs,
        "all_pads": all_pads,
        "diff_nets": diff_nets,
    }
    return report, ctx


def audit_placement(
    board: dict[str, Any],
    *,
    placements: dict[str, Any] | None = None,
    ref_board: dict[str, Any] | None = None,
    body_db: dict[str, list[Any]] | None = None,
    min_courtyard_gap_mm: float = 0.25,
    edge_clearance_mm: float = 0.25,
    hole_head_diameter_mm: float = 4.5,
    decap_max_mm: float = 3.0,
    xtal_max_mm: float = 6.0,
    rf_noise_min_mm: float = 6.0,
    density_target_pct: float = 60.0,
) -> dict[str, Any]:
    """Run multi-dimensional zero-trust placement audit on a ``board.json`` dictionary."""
    report, _ctx = _audit_placement_core(
        board,
        placements=placements,
        ref_board=ref_board,
        body_db=body_db,
        min_courtyard_gap_mm=min_courtyard_gap_mm,
        edge_clearance_mm=edge_clearance_mm,
        hole_head_diameter_mm=hole_head_diameter_mm,
        decap_max_mm=decap_max_mm,
        xtal_max_mm=xtal_max_mm,
        rf_noise_min_mm=rf_noise_min_mm,
        density_target_pct=density_target_pct,
    )
    return report


# ----------------------------------------------------------------------
# Headless Visual Side-by-Side Comparison & Congestion Heatmap Renderer
# ----------------------------------------------------------------------

def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in ("arial.ttf", "DejaVuSans.ttf", "msyh.ttc", "LiberationSans-Regular.ttf"):
        try:
            return ImageFont.truetype(candidate, size=size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _draw_dashed_segment(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    fill: tuple[int, ...],
    width: int = 1,
    dash_px: float = 6.0,
    gap_px: float = 4.0,
) -> None:
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    length = math.hypot(dx, dy)
    if length < 1e-3:
        return
    ux, uy = dx / length, dy / length
    pos = 0.0
    step = max(1.0, dash_px + gap_px)
    while pos < length:
        end = min(length, pos + dash_px)
        draw.line(
            [(p0[0] + ux * pos, p0[1] + uy * pos), (p0[0] + ux * end, p0[1] + uy * end)],
            fill=fill,
            width=width,
        )
        pos += step


def _draw_dashed_poly(
    draw: ImageDraw.ImageDraw,
    pts: list[tuple[float, float]],
    fill: tuple[int, ...],
    width: int = 1,
    dash_px: float = 6.0,
    gap_px: float = 4.0,
) -> None:
    n = len(pts)
    if n < 2:
        return
    for i in range(n):
        _draw_dashed_segment(draw, pts[i], pts[(i + 1) % n], fill=fill, width=width, dash_px=dash_px, gap_px=gap_px)


def _draw_hatched_poly(
    img_overlay: Image.Image,
    pts: list[tuple[float, float]],
    fill_rgba: tuple[int, int, int, int],
    hatch_rgba: tuple[int, int, int, int],
    outline_rgba: tuple[int, int, int, int],
    step_px: int = 8,
) -> None:
    if len(pts) < 3:
        return
    d = ImageDraw.Draw(img_overlay)
    d.polygon(pts, fill=fill_rgba, outline=outline_rgba)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    minx, maxx = int(math.floor(min(xs))), int(math.ceil(max(xs)))
    miny, maxy = int(math.floor(min(ys))), int(math.ceil(max(ys)))
    if maxx - minx < 2 or maxy - miny < 2:
        return
    mask = Image.new("L", img_overlay.size, 0)
    md = ImageDraw.Draw(mask)
    md.polygon(pts, fill=255)
    hatch = Image.new("RGBA", img_overlay.size, (0, 0, 0, 0))
    hd = ImageDraw.Draw(hatch)
    h = maxy - miny
    for x in range(minx - h, maxx + h, max(4, step_px)):
        hd.line([(x, miny), (x + h, maxy)], fill=hatch_rgba, width=1)
    masked = Image.new("RGBA", img_overlay.size, (0, 0, 0, 0))
    masked.paste(hatch, (0, 0), mask)
    img_overlay.alpha_composite(masked)


def _scene_bounds(ctx: dict[str, Any]) -> tuple[float, float, float, float]:
    geoms: list[Any] = []
    if ctx["outline_poly"] is not None:
        geoms.append(ctx["outline_poly"])
    for info in ctx["comps_info"].values():
        geoms.append(info["poly"])
    for mh in ctx["mounting_holes"]:
        geoms.append(mh["poly"])
    for cut in ctx["cutouts"]:
        geoms.append(cut)
    if not geoms:
        return (-10.0, -10.0, 10.0, 10.0)
    minx = min(g.bounds[0] for g in geoms)
    miny = min(g.bounds[1] for g in geoms)
    maxx = max(g.bounds[2] for g in geoms)
    maxy = max(g.bounds[3] for g in geoms)
    pad = max(2.0, 0.05 * max(maxx - minx, maxy - miny, 1.0))
    return (minx - pad, miny - pad, maxx + pad, maxy + pad)


def _render_single_panel(
    title: str,
    report: dict[str, Any],
    ctx: dict[str, Any],
    *,
    panel_w: int,
    panel_h: int,
    scale: float,
    bounds: tuple[float, float, float, float],
    show_ratsnest: bool,
    delta_text: str = "",
) -> Image.Image:
    header_h = 46
    kpi_h = 48
    canvas_h = max(120, panel_h - header_h - kpi_h)
    margin = 16

    minx, miny, maxx, maxy = bounds
    bw = max(maxx - minx, 1e-3)
    bh = max(maxy - miny, 1e-3)
    ox = margin + (panel_w - 2 * margin - bw * scale) * 0.5
    oy = header_h + margin + (canvas_h - 2 * margin - bh * scale) * 0.5

    def to_px(x: float, y: float) -> tuple[float, float]:
        return (ox + (x - minx) * scale, oy + (maxy - y) * scale)

    base = Image.new("RGBA", (panel_w, panel_h), (15, 23, 42, 255))  # #0F172A
    overlay = Image.new("RGBA", (panel_w, panel_h), (0, 0, 0, 0))
    db = ImageDraw.Draw(base)
    do = ImageDraw.Draw(overlay)

    # Header bar
    db.rectangle([0, 0, panel_w, header_h], fill=(30, 41, 59, 255))
    db.line([(0, header_h), (panel_w, header_h)], fill=(51, 65, 85, 255), width=1)
    f_title = _load_font(16)
    f_sub = _load_font(12)
    f_tiny = _load_font(10)
    db.text((14, 12), title, fill=(241, 245, 249, 255), font=f_title)
    gate_ok = bool(report["hard_gate_passed"])
    badge_txt = "GATE PASS" if gate_ok else f"FAIL ({report['mechanical']['hard_collision_total']})"
    badge_bg = (22, 101, 52, 255) if gate_ok else (153, 27, 27, 255)
    badge_fg = (187, 247, 208, 255) if gate_ok else (254, 202, 202, 255)
    bw_px = max(78, len(badge_txt) * 7 + 16)
    bx0 = panel_w - bw_px - 12
    db.rounded_rectangle([bx0, 10, bx0 + bw_px, 34], radius=6, fill=badge_bg)
    db.text((bx0 + 9, 15), badge_txt, fill=badge_fg, font=f_sub)

    # Subtle engineering grid inside board viewport
    grid_step = 5.0 if max(bw, bh) <= 80.0 else 10.0
    gx = math.floor(minx / grid_step) * grid_step
    while gx <= maxx:
        px, _ = to_px(gx, 0.0)
        if 4 < px < panel_w - 4:
            db.line([(px, header_h + 2), (px, header_h + canvas_h - 2)], fill=(23, 35, 56, 255), width=1)
        gx += grid_step
    gy = math.floor(miny / grid_step) * grid_step
    while gy <= maxy:
        _, py = to_px(0.0, gy)
        if header_h + 2 < py < header_h + canvas_h - 2:
            db.line([(4, py), (panel_w - 4, py)], fill=(23, 35, 56, 255), width=1)
        gy += grid_step

    # Board outline
    if ctx["outline_poly"] is not None:
        opolys = (
            list(ctx["outline_poly"].geoms)
            if hasattr(ctx["outline_poly"], "geoms")
            else [ctx["outline_poly"]]
        )
        for op in opolys:
            ext_pts = [to_px(x, y) for x, y in op.exterior.coords]
            if len(ext_pts) >= 3:
                do.polygon(ext_pts, fill=(20, 42, 38, 220), outline=(148, 163, 184, 240))
                do.line(ext_pts + [ext_pts[0]], fill=(203, 213, 225, 255), width=2)

    # Cutouts (hatched dark openings)
    for cpoly in ctx["cutouts"]:
        parts = list(cpoly.geoms) if hasattr(cpoly, "geoms") else [cpoly]
        for cp in parts:
            pts = [to_px(x, y) for x, y in cp.exterior.coords]
            _draw_hatched_poly(
                overlay,
                pts,
                fill_rgba=(2, 6, 23, 235),
                hatch_rgba=(71, 85, 105, 180),
                outline_rgba=(148, 163, 184, 220),
                step_px=7,
            )

    # Component keepouts
    for ko in ctx["keepouts"]:
        kp = ko["poly"]
        parts = list(kp.geoms) if hasattr(kp, "geoms") else [kp]
        for part in parts:
            pts = [to_px(x, y) for x, y in part.exterior.coords]
            _draw_hatched_poly(
                overlay,
                pts,
                fill_rgba=(190, 18, 60, 42),
                hatch_rgba=(244, 63, 94, 95),
                outline_rgba=(244, 63, 94, 180),
                step_px=8,
            )

    # Mounting holes / screw-head keepout rings
    for mh in ctx["mounting_holes"]:
        hp = mh["poly"]
        parts = list(hp.geoms) if hasattr(hp, "geoms") else [hp]
        for part in parts:
            ring_pts = [to_px(x, y) for x, y in list(part.exterior.coords)[:-1]]
            do.polygon(ring_pts, fill=(148, 163, 184, 42))
            _draw_dashed_poly(do, ring_pts, fill=(203, 213, 225, 200), width=1, dash_px=5.0, gap_px=3.0)
        cx_p, cy_p = to_px(mh["x"], mh["y"])
        dr_px = max(2.0, (mh["drill_mm"] * 0.5) * scale)
        do.ellipse(
            [cx_p - dr_px, cy_p - dr_px, cx_p + dr_px, cy_p + dr_px],
            fill=(2, 6, 23, 255),
            outline=(148, 163, 184, 255),
            width=1,
        )

    base.alpha_composite(overlay)
    comp_layer = Image.new("RGBA", (panel_w, panel_h), (0, 0, 0, 0))
    dc = ImageDraw.Draw(comp_layer)

    # Component footprints: draw BOT first, then TOP on top for clear layering
    for draw_side in ("BOT", "TOP"):
        for info in ctx["comps_info"].values():
            if info["side"] != draw_side or info["zone"] == "MOUNTING":
                continue
            hex_c = ZONE_PALETTE.get(info["zone"], "#CBD5E1")
            fill_alpha = 72 if draw_side == "BOT" else 118
            border_alpha = 185 if draw_side == "BOT" else 245
            poly = info["poly"]
            parts = list(poly.geoms) if hasattr(poly, "geoms") else [poly]
            for part in parts:
                pts = [to_px(x, y) for x, y in list(part.exterior.coords)[:-1]]
                if len(pts) < 3:
                    continue
                dc.polygon(pts, fill=_hex_to_rgba(hex_c, fill_alpha))
                if draw_side == "BOT":
                    _draw_dashed_poly(dc, pts, fill=_hex_to_rgba(hex_c, border_alpha), width=1, dash_px=4.0, gap_px=3.0)
                else:
                    dc.line(pts + [pts[0]], fill=_hex_to_rgba(hex_c, border_alpha), width=2)

    base.alpha_composite(comp_layer)

    # Subtle ratsnest MST overlay
    if show_ratsnest and ctx["mst_edges"]:
        rn_layer = Image.new("RGBA", (panel_w, panel_h), (0, 0, 0, 0))
        dr = ImageDraw.Draw(rn_layer)
        rn_colors = {
            "diff_pair": (250, 204, 21, 130),
            "clock": (250, 204, 21, 120),
            "power": (249, 115, 22, 85),
            "analog": (45, 212, 191, 95),
            "signal": (56, 189, 248, 52),
        }
        for edge in ctx["mst_edges"]:
            p0 = to_px(edge["a"][0], edge["a"][1])
            p1 = to_px(edge["b"][0], edge["b"][1])
            w = 2 if edge["bucket"] in ("diff_pair", "clock") else 1
            dr.line([p0, p1], fill=rn_colors.get(edge["bucket"], (56, 189, 248, 52)), width=w)
        base.alpha_composite(rn_layer)

    # Refdes labels on larger parts
    label_layer = Image.new("RGBA", (panel_w, panel_h), (0, 0, 0, 0))
    dl = ImageDraw.Draw(label_layer)
    for info in ctx["comps_info"].values():
        if info["zone"] == "MOUNTING":
            continue
        bx0, by0, bx1, by1 = info["poly"].bounds
        pw = (bx1 - bx0) * scale
        ph = (by1 - by0) * scale
        if max(pw, ph) < 26.0 or min(pw, ph) < 12.0:
            continue
        lx, ly = to_px(0.5 * (bx0 + bx1), 0.5 * (by0 + by1))
        txt = info["ref"]
        dl.text((lx, ly), txt, fill=(248, 250, 252, 235), font=f_tiny, anchor="mm")

    # Highlight hard collisions (red rings/crosshairs) and tight gaps (orange-red rings)
    mech = report["mechanical"]
    hard_pts: list[tuple[float, float]] = []
    for key in ("body_overlaps", "body_3d_overlaps", "out_of_board", "mounting_hole_intrusions", "keepout_intrusions"):
        for rec in mech.get(key, []):
            hard_pts.append((float(rec["x"]), float(rec["y"])))

    for wx, wy in hard_pts:
        px, py = to_px(wx, wy)
        r = 12
        dl.ellipse([px - r, py - r, px + r, py + r], outline=(255, 51, 85, 255), width=3)
        dl.ellipse([px - r - 4, py - r - 4, px + r + 4, py + r + 4], outline=(255, 51, 85, 110), width=2)
        dl.line([(px - r - 6, py), (px + r + 6, py)], fill=(255, 51, 85, 230), width=2)
        dl.line([(px, py - r - 6), (px, py + r + 6)], fill=(255, 51, 85, 230), width=2)

    for tg in ctx["tight_gap_pairs"]:
        px, py = to_px(float(tg["x"]), float(tg["y"]))
        r = 7
        dl.ellipse([px - r, py - r, px + r, py + r], outline=(251, 146, 60, 230), width=2)

    # Highlight connector backside shadow active violations (amber dashed box/ring)
    eng_r = report["engineering"]
    for sv in (eng_r.get("connector_backside_shadow") or {}).get("active_violations", []):
        px, py = to_px(float(sv["x"]), float(sv["y"]))
        r = 9
        dl.ellipse([px - r, py - r, px + r, py + r], outline=(245, 158, 11, 240), width=2)

    # Highlight long fixed TP stubs (magenta dashed vector from TP to nearest active pad)
    for tpv in (eng_r.get("fixed_tp_stubs") or {}).get("violations", []):
        p0 = to_px(float(tpv["x"]), float(tpv["y"]))
        p1 = to_px(float(tpv["target_x"]), float(tpv["target_y"]))
        col = (244, 63, 94, 220) if tpv.get("is_high_speed") else (232, 121, 249, 190)
        _draw_dashed_segment(dl, p0, p1, fill=col, width=2, dash_px=6.0, gap_px=4.0)
        dl.ellipse([p0[0] - 5, p0[1] - 5, p0[0] + 5, p0[1] + 5], outline=col, width=2)

    base.alpha_composite(label_layer)

    # Bottom KPI strip
    y0 = panel_h - kpi_h
    db.rectangle([0, y0, panel_w, panel_h], fill=(30, 41, 59, 255))
    db.line([(0, y0), (panel_w, y0)], fill=(51, 65, 85, 255), width=1)
    rout = report["routability"]
    eng = report["engineering"]
    decap_str = f"{eng['decap_within_limit']}/{eng['decap_total']}"
    line1 = (
        f"HPWL {rout['total_hpwl_mm']:.1f} mm  |  Cross {rout['ratsnest_crossings']}  |  "
        f"Coll {mech['hard_collision_total']}  |  Decap<={eng['decap_limit_mm']:.1f} {decap_str}  |  "
        f"Dens {rout['max_side_density_pct']:.1f}%"
    )
    db.text((12, y0 + 8), line1, fill=(226, 232, 240, 255), font=f_sub)
    line2 = f"Score {report['score_100']:.1f}/100  |  TightGaps {rout['tight_gap_count']}  |  Comps {report['component_count']}"
    if delta_text:
        line2 += f"  |  {delta_text}"
    db.text((12, y0 + 27), line2, fill=(148, 163, 184, 255), font=f_tiny)
    return base


def _render_legend_bar(width: int) -> Image.Image:
    font = _load_font(11)
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    entries = [(zone, ZONE_PALETTE[zone]) for zone in ZONE_ORDER]
    row_h = 22
    pad_x = 14
    gap_x = 14
    rows: list[list[tuple[str, str, float]]] = [[]]
    x = float(pad_x)
    for label, hx in [*entries, ("COLLISION", "#FF3355")]:
        txt_w = float(probe.textlength(label, font=font))
        item_w = 17.0 + txt_w + gap_x
        if x + item_w > width - pad_x and rows[-1]:
            rows.append([])
            x = float(pad_x)
        rows[-1].append((label, hx, x))
        x += item_w
    h = 8 + len(rows) * row_h
    bar = Image.new("RGBA", (width, h), (15, 23, 42, 255))
    d = ImageDraw.Draw(bar)
    d.line([(0, 0), (width, 0)], fill=(51, 65, 85, 255), width=1)
    for r_idx, row in enumerate(rows):
        y = 7 + r_idx * row_h
        for label, hx, ix in row:
            if label == "COLLISION":
                d.ellipse([ix, y, ix + 12, y + 12], outline=(255, 51, 85, 255), width=2)
                d.text((ix + 17, y), label, fill=(252, 165, 165, 255), font=font)
            else:
                d.rectangle([ix, y, ix + 12, y + 12], fill=_hex_to_rgba(hx, 235))
                d.text((ix + 17, y), label, fill=(203, 213, 225, 255), font=font)
    return bar


def _heat_color(t: float) -> tuple[int, int, int]:
    """Map normalized congestion ``t in [0, 1]`` to dark-slate -> cyan -> yellow -> red."""
    t = max(0.0, min(1.0, t))
    stops = (
        (0.00, (11, 17, 32)),
        (0.25, (29, 78, 216)),
        (0.50, (6, 182, 212)),
        (0.75, (250, 204, 21)),
        (1.00, (239, 68, 68)),
    )
    for i in range(len(stops) - 1):
        t0, c0 = stops[i]
        t1, c1 = stops[i + 1]
        if t <= t1:
            u = (t - t0) / max(t1 - t0, 1e-6)
            return (
                int(c0[0] + (c1[0] - c0[0]) * u),
                int(c0[1] + (c1[1] - c0[1]) * u),
                int(c0[2] + (c1[2] - c0[2]) * u),
            )
    return stops[-1][1]


def _build_heatmap_grid(
    ctx: dict[str, Any],
    bounds: tuple[float, float, float, float],
    gw: int,
    gh: int,
) -> tuple[list[list[float]], float]:
    """Rasterize and smooth weighted MST ratsnest density over ``bounds``."""
    minx, miny, maxx, maxy = bounds
    bw = max(maxx - minx, 1e-3)
    bh = max(maxy - miny, 1e-3)
    grid = [[0.0] * gw for _ in range(gh)]

    def to_grid(x: float, y: float) -> tuple[float, float]:
        gx = ((x - minx) / bw) * (gw - 1)
        gy = ((maxy - y) / bh) * (gh - 1)
        return gx, gy

    # Accumulate weighted MST ratsnest density across the coarse grid
    for edge in ctx["mst_edges"]:
        w = HPWL_WEIGHTS.get(edge["bucket"], 1.0)
        x0, y0 = to_grid(edge["a"][0], edge["a"][1])
        x1, y1 = to_grid(edge["b"][0], edge["b"][1])
        steps = max(2, int(math.ceil(math.hypot(x1 - x0, y1 - y0) * 1.5)))
        for k in range(steps + 1):
            u = k / steps
            ix = int(round(x0 + (x1 - x0) * u))
            iy = int(round(y0 + (y1 - y0) * u))
            if 0 <= ix < gw and 0 <= iy < gh:
                grid[iy][ix] += w

    # Simple separable Gaussian-like 3-tap smoothing pass (2 iterations)
    for _ in range(2):
        tmp = [[0.0] * gw for _ in range(gh)]
        for y in range(gh):
            row = grid[y]
            for x in range(gw):
                acc = row[x] * 0.5
                if x > 0:
                    acc += row[x - 1] * 0.25
                if x + 1 < gw:
                    acc += row[x + 1] * 0.25
                tmp[y][x] = acc
        nxt = [[0.0] * gw for _ in range(gh)]
        for y in range(gh):
            for x in range(gw):
                acc = tmp[y][x] * 0.5
                if y > 0:
                    acc += tmp[y - 1][x] * 0.25
                if y + 1 < gh:
                    acc += tmp[y + 1][x] * 0.25
                nxt[y][x] = acc
        grid = nxt

    peak = max((max(row) for row in grid), default=0.0)
    return grid, peak


def _render_heatmap_panel(
    ctx: dict[str, Any],
    report: dict[str, Any],
    *,
    title: str,
    bounds: tuple[float, float, float, float],
    cw: int,
    ch: int,
    grid: list[list[float]],
    peak: float,
    header_h: int = 38,
    font_size: int = 13,
) -> Image.Image:
    minx, miny, maxx, maxy = bounds
    bw = max(maxx - minx, 1e-3)
    bh = max(maxy - miny, 1e-3)
    gh = len(grid)
    gw = len(grid[0]) if gh else 1
    hm_small = Image.new("RGB", (gw, gh))
    px = hm_small.load()
    for y in range(gh):
        for x in range(gw):
            val = (grid[y][x] / peak) if peak > 1e-9 else 0.0
            px[x, y] = _heat_color(val ** 0.75)

    hm_big = hm_small.resize((cw, ch), Image.Resampling.BICUBIC)
    canvas = Image.new("RGBA", (cw, ch + header_h), (15, 23, 42, 255))
    canvas.paste(hm_big.convert("RGBA"), (0, header_h))
    d = ImageDraw.Draw(canvas)
    d.rectangle([0, 0, cw, header_h], fill=(30, 41, 59, 255))
    d.line([(0, header_h), (cw, header_h)], fill=(51, 65, 85, 255), width=1)
    d.text(
        (12, max(6, (header_h - font_size) // 2 - 1)),
        f"{title}  |  Crossings {report['routability']['ratsnest_crossings']}  |  HPWL {report['routability']['total_hpwl_mm']:.1f} mm",
        fill=(241, 245, 249, 255),
        font=_load_font(font_size),
    )

    if ctx["outline_poly"] is not None:
        opolys = (
            list(ctx["outline_poly"].geoms)
            if hasattr(ctx["outline_poly"], "geoms")
            else [ctx["outline_poly"]]
        )
        for op in opolys:
            pts = [
                (((x - minx) / bw) * (cw - 1), header_h + ((maxy - y) / bh) * (ch - 1))
                for x, y in op.exterior.coords
            ]
            if len(pts) >= 3:
                d.line(pts + [pts[0]], fill=(248, 250, 252, 220), width=2)
    return canvas


def _render_heatmap_png(
    ctx: dict[str, Any],
    report: dict[str, Any],
    out_path: Path,
    *,
    px_per_mm: float = 24.0,
    ref_ctx: dict[str, Any] | None = None,
    ref_report: dict[str, Any] | None = None,
    title_left: str = "Human Reference",
    title_right: str = "Candidate",
) -> dict[str, Any]:
    bounds_r = _scene_bounds(ctx)
    rw = max(bounds_r[2] - bounds_r[0], 1e-3)
    rh = max(bounds_r[3] - bounds_r[1], 1e-3)
    side_by_side = ref_ctx is not None and ref_report is not None

    if side_by_side and ref_ctx is not None and ref_report is not None:
        bounds_l = _scene_bounds(ref_ctx)
        lw = max(bounds_l[2] - bounds_l[0], 1e-3)
        lh = max(bounds_l[3] - bounds_l[1], 1e-3)
        max_w_mm = max(lw, rw)
        max_h_mm = max(lh, rh)
    else:
        bounds_l = bounds_r
        max_w_mm = rw
        max_h_mm = rh

    scale = max(2.0, float(px_per_mm))
    max_dim = max(max_w_mm * scale, max_h_mm * scale)
    if max_dim > 1600.0:
        scale *= 1600.0 / max_dim
    elif max_dim < 480.0:
        scale *= 480.0 / max_dim

    header_h = 38
    margin = 16
    min_cw = 560 if side_by_side else 480
    cw = max(min_cw, int(round(max_w_mm * scale)) + 2 * margin)
    ch = max(360, int(round(max_h_mm * scale)) + 2 * margin)
    gw = max(64, min(220, cw // 4))
    gh = max(48, min(180, ch // 4))

    def _fit_bounds(bounds: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        bx0, by0, bx1, by1 = bounds
        bw = max(bx1 - bx0, 1e-3)
        bh = max(by1 - by0, 1e-3)
        target_aspect = cw / max(ch, 1)
        cur_aspect = bw / bh
        if cur_aspect < target_aspect:
            pad_x = 0.5 * (bh * target_aspect - bw)
            return (bx0 - pad_x, by0, bx1 + pad_x, by1)
        pad_y = 0.5 * (bw / target_aspect - bh)
        return (bx0, by0 - pad_y, bx1, by1 + pad_y)

    if side_by_side and ref_ctx is not None and ref_report is not None:
        fit_l = _fit_bounds(bounds_l)
        fit_r = _fit_bounds(bounds_r)
        panel_bw = max(fit_l[2] - fit_l[0], fit_r[2] - fit_r[0])
        panel_bh = max(fit_l[3] - fit_l[1], fit_r[3] - fit_r[1])

        def _expand_centered(b: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
            cx_b = 0.5 * (b[0] + b[2])
            cy_b = 0.5 * (b[1] + b[3])
            return (cx_b - 0.5 * panel_bw, cy_b - 0.5 * panel_bh, cx_b + 0.5 * panel_bw, cy_b + 0.5 * panel_bh)

        fit_l = _expand_centered(fit_l)
        fit_r = _expand_centered(fit_r)
        grid_l, peak_l = _build_heatmap_grid(ref_ctx, fit_l, gw, gh)
        grid_r, peak_r = _build_heatmap_grid(ctx, fit_r, gw, gh)
        shared_peak = max(peak_l, peak_r)
        left_panel = _render_heatmap_panel(
            ref_ctx,
            ref_report,
            title=title_left,
            bounds=fit_l,
            cw=cw,
            ch=ch,
            grid=grid_l,
            peak=shared_peak,
            header_h=header_h,
            font_size=12,
        )
        right_panel = _render_heatmap_panel(
            ctx,
            report,
            title=title_right,
            bounds=fit_r,
            cw=cw,
            ch=ch,
            grid=grid_r,
            peak=shared_peak,
            header_h=header_h,
            font_size=12,
        )
        sep = 4
        canvas = Image.new("RGBA", (cw * 2 + sep, ch + header_h), (51, 65, 85, 255))
        canvas.paste(left_panel, (0, 0))
        canvas.paste(right_panel, (cw + sep, 0))
    else:
        fit_r = _fit_bounds(bounds_r)
        grid_r, peak_r = _build_heatmap_grid(ctx, fit_r, gw, gh)
        canvas = _render_heatmap_panel(
            ctx,
            report,
            title="Ratsnest Congestion Heatmap",
            bounds=fit_r,
            cw=cw,
            ch=ch,
            grid=grid_r,
            peak=peak_r,
            header_h=header_h,
            font_size=14,
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out_path, format="PNG")
    return {
        "path": str(out_path),
        "width": canvas.width,
        "height": canvas.height,
        "side_by_side": side_by_side,
    }


def render_placement_comparison(
    board: dict[str, Any],
    output_path: str | Path,
    *,
    placements: dict[str, Any] | None = None,
    ref_board: dict[str, Any] | None = None,
    body_db: dict[str, list[Any]] | None = None,
    heatmap_path: str | Path | None = None,
    px_per_mm: float = 24.0,
    show_ratsnest: bool = True,
    audit_kwargs: dict[str, Any] | None = None,
    title_left: str = "Human Reference Placement",
    title_right: str = "AI Free Placement",
    title_single: str = "Placement Audit",
) -> dict[str, Any]:
    """Render single or side-by-side placement audit PNG (and optional congestion heatmap PNG)."""
    kw = dict(audit_kwargs or {})
    report, ctx = _audit_placement_core(
        board,
        placements=placements,
        ref_board=ref_board,
        body_db=body_db,
        **kw,
    )

    bounds_r = _scene_bounds(ctx)
    rw = max(bounds_r[2] - bounds_r[0], 1e-3)
    rh = max(bounds_r[3] - bounds_r[1], 1e-3)

    if ref_board is not None:
        ref_report, ref_ctx = _audit_placement_core(ref_board, placements=None, ref_board=None, body_db=None, **kw)
        bounds_l = _scene_bounds(ref_ctx)
        lw = max(bounds_l[2] - bounds_l[0], 1e-3)
        lh = max(bounds_l[3] - bounds_l[1], 1e-3)
        max_w_mm = max(lw, rw)
        max_h_mm = max(lh, rh)
    else:
        ref_report = None
        ref_ctx = None
        bounds_l = bounds_r
        max_w_mm = rw
        max_h_mm = rh

    scale = max(2.0, float(px_per_mm))
    max_canvas_dim = max(max_w_mm * scale, max_h_mm * scale)
    if max_canvas_dim > 1600.0:
        scale *= 1600.0 / max_canvas_dim

    header_h = 46
    kpi_h = 48
    margin = 16
    panel_w = max(560, int(math.ceil(max_w_mm * scale)) + 2 * margin)
    panel_h = max(420, int(math.ceil(max_h_mm * scale)) + 2 * margin + header_h + kpi_h)

    if ref_board is not None and ref_report is not None and ref_ctx is not None:
        scale_l = min((panel_w - 2 * margin) / max(bounds_l[2] - bounds_l[0], 1e-3), (panel_h - header_h - kpi_h - 2 * margin) / max(bounds_l[3] - bounds_l[1], 1e-3))
        scale_r = min((panel_w - 2 * margin) / rw, (panel_h - header_h - kpi_h - 2 * margin) / rh)
        unified_scale = min(scale_l, scale_r)
        left_img = _render_single_panel(
            title_left,
            ref_report,
            ref_ctx,
            panel_w=panel_w,
            panel_h=panel_h,
            scale=unified_scale,
            bounds=bounds_l,
            show_ratsnest=show_ratsnest,
        )
        vs = report.get("vs_reference") or {}
        d_parts: list[str] = []
        if vs.get("hpwl_ratio_vs_ref") is not None:
            d_parts.append(f"HPWL {vs['hpwl_ratio_vs_ref']:.2f}x")
        if vs.get("score_delta") is not None:
            d_parts.append(f"Score {vs['score_delta']:+.1f}")
        right_img = _render_single_panel(
            title_right,
            report,
            ctx,
            panel_w=panel_w,
            panel_h=panel_h,
            scale=unified_scale,
            bounds=bounds_r,
            show_ratsnest=show_ratsnest,
            delta_text=" ".join(d_parts),
        )
        sep = 4
        total_w = panel_w * 2 + sep
        legend = _render_legend_bar(total_w)
        out_img = Image.new("RGBA", (total_w, panel_h + legend.height), (51, 65, 85, 255))
        out_img.paste(left_img, (0, 0))
        out_img.paste(right_img, (panel_w + sep, 0))
        out_img.paste(legend, (0, panel_h))
    else:
        single_scale = min((panel_w - 2 * margin) / rw, (panel_h - header_h - kpi_h - 2 * margin) / rh)
        panel_img = _render_single_panel(
            title_single,
            report,
            ctx,
            panel_w=panel_w,
            panel_h=panel_h,
            scale=single_scale,
            bounds=bounds_r,
            show_ratsnest=show_ratsnest,
        )
        legend = _render_legend_bar(panel_w)
        out_img = Image.new("RGBA", (panel_w, panel_h + legend.height), (15, 23, 42, 255))
        out_img.paste(panel_img, (0, 0))
        out_img.paste(legend, (0, panel_h))

    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_img.convert("RGB").save(out_p, format="PNG")

    result: dict[str, Any] = {
        "output_path": str(out_p),
        "width": out_img.width,
        "height": out_img.height,
        "side_by_side": ref_board is not None,
        "hard_gate_passed": report["hard_gate_passed"],
        "score_100": report["score_100"],
        "report": report,
    }
    if heatmap_path is not None:
        hm_info = _render_heatmap_png(
            ctx,
            report,
            Path(heatmap_path),
            px_per_mm=px_per_mm,
            ref_ctx=ref_ctx,
            ref_report=ref_report,
            title_left=title_left,
            title_right=title_right,
        )
        result["heatmap"] = hm_info
    return result
