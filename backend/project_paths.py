from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BACKEND_DIR.parent
FRONTEND_DIR = PROJECT_DIR / "frontend"
WORKSPACE_DIR = PROJECT_DIR.parent


def default_trace_file():
    name = "results.mcp50.v2.raw.jsonl"
    for directory in (WORKSPACE_DIR, WORKSPACE_DIR.parent):
        if (directory / name).is_file():
            return directory / name
    return WORKSPACE_DIR / name


def trace_input(parser, args):
    if args.jsonl and args.input:
        parser.error("位置参数和 --input 只能指定一个轨迹文件")
    path = (args.input or args.jsonl or default_trace_file()).resolve()
    if not path.is_file():
        parser.error(f"未找到轨迹文件 {path}，请用 --input 指定 JSONL 路径")
    return path
