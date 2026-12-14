"""内部模块守卫的薄壳:说明正文在 common/notentry.py(按路径加载,不经 common 包);找不到时只说一句,同样退出码 2。"""
import pathlib, runpy, sys
def refuse(path):
    for d in pathlib.Path(__file__).resolve().parents:
        if (d / "common/notentry.py").is_file():
            return runpy.run_path(str(d / "common/notentry.py"))["refuse"](path)
    print("error: %s 是内部模块,不单独运行:请按 SKILL.md 运行该技能的入口脚本。" % path, file=sys.stderr)
    return 2
if __name__ == "__main__":
    raise SystemExit(refuse(__file__))
