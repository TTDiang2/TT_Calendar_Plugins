"""从插件自身的类声明生成 registry.json（插件市场的机器可读索引）。

支持两种插件形态：
- 单文件插件：仓库根的 `*.py`（旧格式，继续兼容）
- 插件包：仓库根含 `plugin.json` 的目录（如 `holidays/`），生成器会把它打成
  确定性 zip（`<目录名>.zip`）并写回仓库根，registry 条目 `format` 为 `bundle`，
  `url` 指向 zip。

为什么不手写 registry：插件的 .py 里已经声明了 source_id / display_name /
PROTOCOL_VERSION / 图层清单等信息。手写的索引迟早会和代码漂移——改了代码忘了
改索引，市场上就会出现「说 A 实际是 B」的条目。这里直接 import 插件读声明，
让二者不可能不一致；tests/test_registry.py 负责在 CI 里挡住漂移。

用法：
    python tools/gen_registry.py                       # 校验并写回 registry.json + bundle zip
    python tools/gen_registry.py --check               # 只校验，不写（CI 用）
    python tools/gen_registry.py --repo owner/name --branch main   # 换源

输出刻意做成**字节稳定**（键序固定、插件按 source_id 排序、不含时间戳、zip 条目
固定时间戳且不压缩），这样 --check 就是一次纯字节比对，不会有「每次跑都变」的噪声 diff。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SLUG = "TTDiang2/TT_Calendar_Plugins"
DEFAULT_BRANCH = "main"
REGISTRY_NAME = "registry.json"
PACKAGE_MANIFEST = "plugin.json"
SCHEMA_VERSION = 1


def _load_tt_calendar() -> None:
    """让 tools/ 能在没有安装 tt_calendar 的环境里跑（测试即在 app 源码树内运行）。

    先找同级的 TT_Calendar 源码树，再退到已安装的包。找不到就报错并说清怎么办，
    而不是抛一个难懂的 ModuleNotFoundError。
    """
    try:
        import tt_calendar  # noqa: F401
        return
    except ImportError:
        pass

    for parent in (REPO_ROOT.parent, REPO_ROOT.parent.parent):
        for name in ("TT_Calendar", "tt-calendar", "TT_Calendar_Neo"):
            cand = parent / name
            if (cand / "tt_calendar" / "__init__.py").exists():
                sys.path.insert(0, str(cand))
                return

    raise SystemExit(
        "找不到 tt_calendar 包。请在 TT_Calendar 源码树内运行本脚本，"
        "或先 pip install 后再运行（插件仓库的测试同样依赖它）。"
    )


def plugin_files() -> list[Path]:
    """仓库根下的单文件插件。排除下划线开头、tools/、tests/ 与非 .py。"""
    out = [
        p for p in REPO_ROOT.glob("*.py")
        if not p.name.startswith("_") and p.name != REGISTRY_NAME
    ]
    return sorted(out, key=lambda p: p.name)


def plugin_packages() -> list[Path]:
    """仓库根下的插件包源目录：含 plugin.json 的直接子目录。"""
    out = []
    for p in sorted(REPO_ROOT.iterdir(), key=lambda x: x.name):
        if p.is_dir() and not p.name.startswith((".", "_")) and (p / PACKAGE_MANIFEST).is_file():
            out.append(p)
    return out


def _load_source_classes(path: Path) -> tuple[Any, list[type]]:
    """加载一个插件入口 .py，返回 (module, Source 子类列表)。"""
    from tt_calendar.sources.base import Source

    mod_name = f"_registry_probe_{path.stem}_{abs(hash(str(path))) % 100000}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"{path}: 无法作为 Python 模块加载")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise SystemExit(f"{path}: 加载失败（{exc.__class__.__name__}: {exc}）")
    classes = []
    for name in dir(module):
        obj = getattr(module, name)
        if not isinstance(obj, type) or not issubclass(obj, Source) or obj is Source:
            continue
        if not getattr(obj, "source_id", ""):
            continue
        if getattr(obj, "__abstractmethods__", None):
            continue
        classes.append(obj)
    return module, classes


def _entry_fields(cls: type, file_name: str, url: str, raw: bytes) -> dict[str, Any]:
    inst = cls()
    specs = inst.layer_specs()
    return {
        "source_id": cls.source_id,
        "display_name": cls.display_name,
        "file": file_name,
        "url": url,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": len(raw),
        # 插件要求 ≥ N 的 app；比 app 低的不受影响，只有高的会被加载器拦下
        "protocol_version": int(getattr(cls, "PROTOCOL_VERSION", 1)),
        "group": getattr(cls, "group", "") or cls.display_name,
        "needs_internet": bool(cls.needs_internet),
        "needs_credentials": bool(cls.needs_credentials),
        "refresh_past_days": cls.refresh_past_days,
        "refresh_future_days": cls.refresh_future_days,
        "has_field_specs": inst.field_specs() is not None,
        "layers": [
            {
                "layer_id": s.layer_id,
                "display_name": s.display_name,
                "kind": s.kind,
                "enabled_by_default": bool(s.enabled),
            }
            for s in sorted(specs, key=lambda s: s.layer_id)
        ],
    }


def describe(path: Path, slug: str, branch: str) -> dict[str, Any] | None:
    """加载一个单文件插件，返回它的注册表条目；文件里没有 Source 子类则 None。"""
    _module, classes = _load_source_classes(path)
    if not classes:
        return None
    if len(classes) > 1:
        ids = ", ".join(c.source_id for c in classes)
        raise SystemExit(
            f"{path.name}: 一个文件里出现了多个 Source（{ids}）。"
            "一个文件一个源，否则下载/卸载无法对应。"
        )
    raw = path.read_bytes()
    url = f"https://raw.githubusercontent.com/{slug}/{branch}/{path.name}"
    return _entry_fields(classes[0], path.name, url, raw)


def package_zip_bytes(pkg: Path) -> bytes:
    """把插件包目录打成确定性 zip（固定条目顺序/时间戳、不压缩，跨平台字节一致）。"""
    files: list[Path] = []
    for p in sorted(pkg.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(pkg).parts
        if any(part.startswith(".") or part == "__pycache__" for part in rel_parts):
            continue
        if p.suffix == ".pyc":
            continue
        files.append(p)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for p in files:
            rel = p.relative_to(pkg).as_posix()
            info = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            info.create_system = 0
            info.external_attr = 0o644 << 16
            zf.writestr(info, p.read_bytes())
    return buf.getvalue()


def describe_package(pkg: Path, slug: str, branch: str) -> dict[str, Any]:
    """从插件包目录生成注册表条目（zip 本身由 main 写回仓库根）。"""
    manifest_path = pkg / PACKAGE_MANIFEST
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"{manifest_path}: 无法解析（{exc}）")
    if not isinstance(manifest, dict):
        raise SystemExit(f"{manifest_path}: 必须是 JSON 对象")

    entry_rel = manifest.get("entry")
    if not isinstance(entry_rel, str) or not entry_rel.strip():
        raise SystemExit(f"{manifest_path}: 缺少 entry")
    entry_path = (pkg / entry_rel).resolve()
    if pkg.resolve() not in entry_path.parents or entry_path.suffix != ".py" or not entry_path.is_file():
        raise SystemExit(f"{manifest_path}: entry 不合法或不存在：{entry_rel}")

    _module, classes = _load_source_classes(entry_path)
    if not classes:
        raise SystemExit(f"{entry_path}: 没有发现 Source 子类")
    if len(classes) > 1:
        ids = ", ".join(c.source_id for c in classes)
        raise SystemExit(f"{pkg.name}: 一个插件包里出现了多个 Source（{ids}），一个包一个源")
    cls = classes[0]

    declared_id = manifest.get("source_id")
    if isinstance(declared_id, str) and declared_id and declared_id != cls.source_id:
        raise SystemExit(
            f"{manifest_path}: source_id={declared_id!r} 与入口代码里的 {cls.source_id!r} 不一致"
        )
    if pkg.name != cls.source_id:
        raise SystemExit(
            f"{pkg.name}/: 插件包目录名必须等于 source_id（{cls.source_id!r}），"
            "否则 zip 文件名与安装目录会对不上"
        )

    zip_bytes = package_zip_bytes(pkg)
    zip_name = f"{pkg.name}.zip"
    url = f"https://raw.githubusercontent.com/{slug}/{branch}/{zip_name}"
    entry = _entry_fields(cls, zip_name, url, zip_bytes)
    entry["format"] = "bundle"
    for key in ("version", "description", "author", "category"):
        if isinstance(manifest.get(key), str) and manifest.get(key):
            entry[key] = manifest[key]
    return entry


def build_plugins(slug: str, branch: str) -> tuple[list[dict[str, Any]], dict[str, bytes]]:
    """返回 (插件条目列表, {zip 文件名: zip 字节})。"""
    _load_tt_calendar()
    plugins: list[dict[str, Any]] = []
    artifacts: dict[str, bytes] = {}

    for path in plugin_files():
        entry = describe(path, slug, branch)
        if entry is not None:
            plugins.append(entry)

    for pkg in plugin_packages():
        entry = describe_package(pkg, slug, branch)
        plugins.append(entry)
        artifacts[entry["file"]] = package_zip_bytes(pkg)

    seen: dict[str, str] = {}
    for p in plugins:
        if p["source_id"] in seen:
            raise SystemExit(
                f"source_id 重复：{p['source_id']!r} 同时出现在 "
                f"{seen[p['source_id']]} 与 {p['file']}"
            )
        seen[p["source_id"]] = p["file"]

    if not plugins:
        raise SystemExit("没有发现任何 Source 子类，registry 无从生成")

    return sorted(plugins, key=lambda p: p["source_id"]), artifacts


def build(slug: str, branch: str) -> dict[str, Any]:
    from tt_calendar.sources.base import Source

    plugins, _ = build_plugins(slug, branch)
    return {
        "schema_version": SCHEMA_VERSION,
        "protocol_version": Source.PROTOCOL_VERSION,
        "plugins": plugins,
    }


def render(registry: dict[str, Any]) -> str:
    return json.dumps(registry, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="从插件声明生成 registry.json")
    ap.add_argument("--check", action="store_true",
                    help="只校验 registry.json / bundle zip 是否与插件声明一致，不写文件")
    ap.add_argument("--repo", default=DEFAULT_SLUG, help=f"owner/name（默认 {DEFAULT_SLUG}）")
    ap.add_argument("--branch", default=DEFAULT_BRANCH, help=f"分支（默认 {DEFAULT_BRANCH}）")
    args = ap.parse_args()

    target = REPO_ROOT / REGISTRY_NAME
    plugins, artifacts = build_plugins(args.repo, args.branch)
    from tt_calendar.sources.base import Source

    want = render({
        "schema_version": SCHEMA_VERSION,
        "protocol_version": Source.PROTOCOL_VERSION,
        "plugins": plugins,
    })

    if args.check:
        failed = False
        if not target.exists():
            print(f"✗ {REGISTRY_NAME} 不存在，请先运行：python tools/gen_registry.py")
            failed = True
        elif target.read_text(encoding="utf-8") != want:
            print(f"✗ {REGISTRY_NAME} 与插件声明不一致。")
            print("  改了插件的声明/图层却没重生成索引。修复：python tools/gen_registry.py")
            failed = True
        for name, blob in artifacts.items():
            path = REPO_ROOT / name
            if not path.exists() or path.read_bytes() != blob:
                print(f"✗ {name} 与插件包源目录不一致（缺失或过期）。修复：python tools/gen_registry.py")
                failed = True
        if failed:
            return 1
        print(f"✓ {REGISTRY_NAME} 与插件声明一致（{len(plugins)} 个插件）")
        return 0

    for name, blob in artifacts.items():
        path = REPO_ROOT / name
        if not path.exists() or path.read_bytes() != blob:
            path.write_bytes(blob)
            print(f"✓ 已写入 {name}（{len(blob)} 字节）")
    target.write_text(want, encoding="utf-8")
    print(f"✓ 已写入 {REGISTRY_NAME}（{len(plugins)} 个插件，{len(want.encode('utf-8'))} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
