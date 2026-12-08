"""命令行配好自编版 KiCad（10.99）的用户配置，跳过第一次启动的图形向导，并打开 API 服务。可以重复跑。
  python setup_gui.py
向导出现的三个条件，这里分别处理：
  配置目录   %APPDATA%/kicad/10.99/kicad_common.json 要存在
  库表       fp-lib-table / sym-lib-table / design-block-lib-table 要有效；没有就从官方 10.0 的配置拷过来
             （官方的表链到 C:/Program Files/KiCad/10.0 的库，自编版直接用官方库）
  隐私提示   do_not_show_again 的 update_check_prompt / data_collection_prompt 设为已看过
另外：api.enable_server 打开（agent 要连图形界面）；界面语言跟官方 10.0 一样；不自动检查更新。
"""
import json, os, shutil

APP = os.environ["APPDATA"]
NEW = os.path.join(APP, "kicad", "10.99")
OLD = os.path.join(APP, "kicad", "10.0")
os.makedirs(NEW, exist_ok=True)


def load(p):
    try:
        return json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


done = []
for t in ("fp-lib-table", "sym-lib-table", "design-block-lib-table"):
    dst, src = os.path.join(NEW, t), os.path.join(OLD, t)
    if not os.path.exists(dst):
        if os.path.exists(src):
            shutil.copy(src, dst); done.append(f"拷 {t}")
        else:
            open(dst, "w", encoding="utf-8").write(f"({t.replace('-', '_')}\n\t(version 7)\n)\n"); done.append(f"建空的 {t}")

cp = os.path.join(NEW, "kicad_common.json")
c = load(cp)
old_c = load(os.path.join(OLD, "kicad_common.json"))
dn = c.setdefault("do_not_show_again", {})
for k in ("update_check_prompt", "data_collection_prompt"):
    if not dn.get(k):
        dn[k] = True; done.append(f"{k} 设为已看过")
api = c.setdefault("api", {})
if not api.get("enable_server"):
    api["enable_server"] = True; done.append("打开 API 服务")
lang = old_c.get("system", {}).get("language")
if lang and c.setdefault("system", {}).get("language") != lang:
    c["system"]["language"] = lang; done.append(f"语言 {lang}")
json.dump(c, open(cp, "w", encoding="utf-8"), indent=2, ensure_ascii=False)

kp = os.path.join(NEW, "kicad.json")
k = load(kp)
for sec, key in (("system", "check_for_kicad_updates"), ("pcm", "check_for_updates")):
    if k.setdefault(sec, {}).get(key) is not False:
        k[sec][key] = False; done.append(f"{sec}.{key} 关")
json.dump(k, open(kp, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
print("自编版 KiCad 配置好了：" + ("；".join(done) if done else "本来就是好的"))
