import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

import yaml
from aiohttp import ClientSession, web

log = logging.getLogger("catalog_editor")

OPTS = {}
if os.path.exists("/data/options.json"):
    with open("/data/options.json", encoding="utf-8") as f:
        OPTS = json.load(f)

PATH = OPTS.get(
    "catalog_path",
    "/addon_configs/959b8912_muse_automation_mcp/entity_catalog.yaml",
)
# 書き込み先の許可範囲（v0.2.2、監査対応）: catalog_path は設定値をそのまま
# 信頼せず、解決済みパスが「許可ルート内・ファイル名は entity_catalog.yaml・
# 直上のディレクトリが Muse Automation MCP の設定ディレクトリ」の全てを
# 満たす場合だけ読み書きする。all_addon_configs:rw を持つ以上、設定ミスや
# 改変で想定外のファイルを上書きしないためのコード側の歯止め。
# CATALOG_ALLOWED_ROOT はテストが tmp ディレクトリへ向けるための上書きで、
# 本番（アドオン）では未設定＝既定の /addon_configs を使う。
ALLOWED_ROOT = os.environ.get("CATALOG_ALLOWED_ROOT", "/addon_configs")
CATALOG_FILENAME = "entity_catalog.yaml"


def catalog_path_error(path=None):
    """catalog_path が許可範囲外なら理由文字列、問題なければ None を返す。"""
    p = Path(PATH if path is None else path).resolve()
    root = Path(ALLOWED_ROOT).resolve()
    if p.name != CATALOG_FILENAME:
        return f"ファイル名は {CATALOG_FILENAME} でなければなりません: {p}"
    if root not in p.parents:
        return f"許可ルート {root} の外にあります: {p}"
    parent = p.parent.name
    if parent != "muse_automation_mcp" and not parent.endswith("_muse_automation_mcp"):
        return f"Muse Automation MCP の設定ディレクトリ直下ではありません: {p.parent}"
    return None


PATH_ERROR = catalog_path_error()
if PATH_ERROR:
    log.error("catalog_path が許可範囲外のため、カタログの読み書きを無効化します: %s",
              PATH_ERROR)

# ミラー先（v0.3.5）: Home Assistant Core は /addon_configs を読めないため、
# Varco パネル等の Core 側ツールが entity 説明文を読めるよう、保存のたびに
# アドオン間ファイル交換フォルダ /share へカタログのコピーを置く。空文字で無効。
# CATALOG_MIRROR_ROOT はテスト用上書き（本番は /share）。
MIRROR_PATH = OPTS.get(
    "mirror_path",
    os.environ.get("CATALOG_MIRROR_PATH", "/share/entity_catalog.yaml"),
)
MIRROR_ROOT = os.environ.get("CATALOG_MIRROR_ROOT", "/share")


def mirror_path_error(path=None):
    """mirror_path が許可範囲外なら理由文字列、問題なければ None（空＝無効も None）。"""
    raw = MIRROR_PATH if path is None else path
    if not raw:
        return None
    p = Path(raw).resolve()
    root = Path(MIRROR_ROOT).resolve()
    if p.name != CATALOG_FILENAME:
        return f"ミラー先のファイル名は {CATALOG_FILENAME} でなければなりません: {p}"
    if root not in p.parents and p.parent != root:
        return f"ミラー先が許可ルート {root} の外にあります: {p}"
    if p == Path(PATH).resolve():
        return "ミラー先がカタログ本体と同じパスです"
    return None


def mirror_catalog(content):
    """カタログ内容をミラー先へ原子的にコピーする。

    成功・無効時は None、失敗時は警告文字列を返す（ミラー失敗で
    カタログ保存自体は失敗させない。呼び出し側が UI に警告を出す）。
    """
    if not MIRROR_PATH:
        return None
    err = mirror_path_error()
    if err:
        log.error("mirror_path が許可範囲外のためミラーしません: %s", err)
        return err
    tmp = MIRROR_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, MIRROR_PATH)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        log.error("カタログのミラーに失敗しました (%s): %s", MIRROR_PATH, e)
        return f"ミラー先 {MIRROR_PATH} へ書けませんでした: {e}"
    return None


def sync_mirror():
    """起動時同期: 既存カタログがあればミラーへ反映する（再保存不要にする）。"""
    if catalog_path_error() or not os.path.exists(PATH):
        return None
    try:
        with open(PATH, encoding="utf-8") as f:
            content = f.read()
    except OSError as e:
        log.error("起動時ミラー同期でカタログを読めませんでした: %s", e)
        return str(e)
    return mirror_catalog(content)
HA = "http://supervisor/core/api"
HEADERS = {"Authorization": "Bearer " + os.environ.get("SUPERVISOR_TOKEN", "")}
WARN_DOMAINS = ["lock", "cover", "alarm_control_panel"]
# 履歴 level が full のとき特に注意が要るドメイン（位置情報などの生ログが渡る）
HISTORY_FULL_WARN_DOMAINS = ["device_tracker", "person", "camera"]
# summary でも滞在時間・遷移時刻から行動パターンが推測できるドメイン
HISTORY_PRIVACY_WARN_DOMAINS = ["device_tracker", "person"]
HISTORY_LEVELS = ["off", "summary", "full"]
DEFAULT_HEADER = "# entity_catalog.yaml (Entity Catalog Editor で生成)\n"
MAX_DESCRIPTION_LEN = 1000  # ha-muse-automation-mcp 側の上限と一致させる
# entity_id の厳格な形式（HA の規則: 小文字ドメイン . 小文字 object_id）
ENTITY_ID_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z0-9_]+$")
MAX_SELECTED = 1000  # 1回の保存で扱う entity 数の上限（descriptions / history の件数上限も同じ）
MAX_BODY_SIZE = 1024 * 1024  # リクエストボディ上限 1MB（aiohttp client_max_size）


def is_valid_entity_id(value):
    return isinstance(value, str) and bool(ENTITY_ID_RE.match(value))


class SaveValidationError(ValueError):
    """保存リクエストの検証エラー。invalid に問題のある ID を入れる。"""

    def __init__(self, message, invalid=None):
        super().__init__(message)
        self.invalid = invalid or []


class CatalogPathError(RuntimeError):
    """catalog_path が許可範囲外のため書き込みを拒否する（ファイルは開かない）。"""


def validate_save_payload(body, known_ids):
    """保存ペイロードを検証し、正規化済みの (selected, descriptions, history_levels) を返す。

    selected / descriptions のキー / history のキーはすべて、形式が正しく、
    かつ HA に実在するか既存カタログに載っている ID でなければならない。
    問題があれば SaveValidationError（HTTP 400 相当）を送出する（黙って落とさない）。
    """
    if not isinstance(body, dict):
        raise SaveValidationError("リクエストボディは JSON オブジェクトです")
    raw_selected = body.get("selected", [])
    if not isinstance(raw_selected, list):
        raise SaveValidationError("selected はリストです")
    invalid = []
    selected = []
    for s in raw_selected:
        if not is_valid_entity_id(s):
            invalid.append(s if isinstance(s, str) else repr(s))
        elif s not in known_ids:
            invalid.append(s)
        elif s not in selected:
            selected.append(s)
    if invalid:
        raise SaveValidationError("selected に不正な entity_id があります", invalid)
    if len(selected) > MAX_SELECTED:
        raise SaveValidationError(f"selected は {MAX_SELECTED} 件までです")
    selected.sort()

    def clean_map(raw, name):
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise SaveValidationError(f"{name} はオブジェクトです")
        if len(raw) > MAX_SELECTED:
            raise SaveValidationError(f"{name} は {MAX_SELECTED} 件までです")
        bad = [k for k in raw if not is_valid_entity_id(k) or k not in known_ids]
        if bad:
            raise SaveValidationError(f"{name} に不正な entity_id があります", bad)
        return raw

    descriptions = {
        k: clean_description(v)
        for k, v in clean_map(body.get("descriptions"), "descriptions").items()
    }
    history_levels = {
        k: clean_history_level(v)
        for k, v in clean_map(body.get("history"), "history").items()
    }
    return selected, descriptions, history_levels


def clean_history_level(value):
    """history.level を正規化する（不正値は off に倒す。サーバー側の解析と一致）。"""
    return value if value in HISTORY_LEVELS else "off"


def entity_history_level(entry):
    hist = entry.get("history")
    if isinstance(hist, dict):
        return clean_history_level(hist.get("level"))
    return "off"


def clean_description(value):
    """description を値として正規化する（文字列以外は空、空白除去、上限で切り詰め）。"""
    if not isinstance(value, str):
        return ""
    return value.strip()[:MAX_DESCRIPTION_LEN]


def load_raw():
    if catalog_path_error():
        return "", {}
    try:
        with open(PATH, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return "", {}
    return text, (yaml.safe_load(text) or {})


def write_catalog(content):
    """検証済みコンテンツをカタログへ書く（.tmp へ書いてから os.replace で差し替え）。

    catalog_path が許可範囲外なら CatalogPathError を送出し、ファイルには
    一切触れない。書き込みや差し替えに失敗した場合は例外をそのまま伝播させ、
    既存カタログは元のまま残る（一時ファイルは掃除する）。差し替え前に
    PATH + ".bak" へバックアップを取る（従来動作）。
    """
    err = catalog_path_error()
    if err:
        raise CatalogPathError(err)
    if os.path.exists(PATH):
        shutil.copy2(PATH, PATH + ".bak")
    tmp = PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # 本体が書けた後にだけミラーする。戻り値はミラー警告（無ければ None）。
    return mirror_catalog(content)


def old_entities(data):
    return {
        e["entity_id"]: e
        for e in data.get("entities", []) or []
        if isinstance(e, dict) and "entity_id" in e
    }


async def fetch_names():
    async with ClientSession() as s:
        async with s.get(HA + "/states", headers=HEADERS) as r:
            r.raise_for_status()
            states = await r.json()
    return {
        st["entity_id"]: st.get("attributes", {}).get("friendly_name", "")
        for st in states
    }


# 所属情報は area / label の側から一括で引く（v0.3.2、MCP 側 v0.7.3 と同一方式）。
# 旧方式（entity ごとに area_id(e) / labels(e)）は実機で全件 null になったため廃止。
# area_entities は直接割り当て＋device 経由の継承の両方を含む（HA 公式）。
# テンプレート内では dict.update 等のインプレース変更を使わないこと。
# HA の Jinja は ImmutableSandboxedEnvironment で、ミュータブルオブジェクトの
# 変更は SecurityError になる（v0.3.2 の実機全件失敗の原因）。namespace 変数への
# 新しいリストの再束縛（ns.rows = ns.rows + [...]）を使う標準パターンにする。
# 返却は行リスト: area 側 [entity_id, area_id, area_name, floor_id, floor_name]、
# label 側 [entity_id, label_id, label_name]。
AREAS_TEMPLATE = (
    "{% set ns = namespace(rows=[]) %}"
    "{% for aid in areas() %}"
    "{% set an = area_name(aid) %}"
    "{% set fid = floor_id(aid) %}"
    "{% set fn = floor_name(aid) %}"
    "{% for e in area_entities(aid) %}"
    "{% set ns.rows = ns.rows + [[e, aid, an, fid, fn]] %}"
    "{% endfor %}"
    "{% endfor %}"
    "{{ ns.rows | tojson }}"
)
LABELS_TEMPLATE = (
    "{% set ns = namespace(rows=[]) %}"
    "{% for lid in labels() %}"
    "{% set ln = label_name(lid) %}"
    "{% for e in label_entities(lid) %}"
    "{% set ns.rows = ns.rows + [[e, lid, ln]] %}"
    "{% endfor %}"
    "{% endfor %}"
    "{{ ns.rows | tojson }}"
)

# 所属情報は滅多に変わらないため、area 側・label 側を独立に 60 秒キャッシュする
ORG_CACHE_TTL_SECONDS = 60.0
_AREA_MAP_CACHE = {"ts": 0.0, "data": None}
_LABEL_MAP_CACHE = {"ts": 0.0, "data": None}


async def _fetch_map(template, kind, cache):
    """集合側テンプレート（行リスト）を描画し、entity_id キーの dict に組み立てて返す。

    area 側の行は [entity_id, area_id, area_name, floor_id, floor_name]、
    label 側の行は [entity_id, label_id, label_name]（label は entity ごとに集約）。
    失敗時は {}（キャッシュしない）。
    """
    if cache["data"] is not None and time.monotonic() - cache["ts"] < ORG_CACHE_TTL_SECONDS:
        return cache["data"]
    try:
        async with ClientSession() as s:
            async with s.post(HA + "/template", headers=HEADERS,
                              json={"template": template}) as r:
                r.raise_for_status()
                raw = json.loads(await r.text())
    except Exception as e:  # noqa: BLE001 - 所属情報は表示専用。失敗しても一覧は出す
        log.warning("%s の取得に失敗（未所属として表示します）: %s", kind, e)
        return {}
    if not isinstance(raw, list):
        log.warning("%s の取得結果が list ではありません: %r", kind, type(raw))
        return {}
    out = {}
    for row in raw:
        if not (isinstance(row, (list, tuple)) and len(row) >= 3 and isinstance(row[0], str)):
            continue
        if kind == "area":
            if len(row) >= 5:
                out[row[0]] = [row[1], row[2], row[3], row[4]]
        else:
            out.setdefault(row[0], []).append([row[1], row[2]])
    cache.update({"ts": time.monotonic(), "data": out})
    return out


async def fetch_org(entity_ids):
    """entity_id -> {area_id, area, floor_id, floor_name, labels:[{id, name}]}。

    area 側と label 側は独立に取得され、片方が失敗してももう片方は返る。
    """
    ids = [i for i in entity_ids if is_valid_entity_id(i)]
    if not ids:
        return {}
    area_map = await _fetch_map(AREAS_TEMPLATE, "area", _AREA_MAP_CACHE)
    label_map = await _fetch_map(LABELS_TEMPLATE, "label", _LABEL_MAP_CACHE)
    out = {}
    for eid in ids:
        a = area_map.get(eid)
        area_id = area_name = floor_id = floor_name = None
        if isinstance(a, (list, tuple)) and len(a) >= 4:
            area_id, area_name, floor_id, floor_name = a[0], a[1], a[2], a[3]
        out[eid] = {
            "area_id": area_id,
            "area": area_name,
            "floor_id": floor_id,
            "floor_name": floor_name,
            "labels": [
                {"id": pair[0], "name": pair[1] if len(pair) > 1 else None}
                for pair in (label_map.get(eid) or [])
                if isinstance(pair, (list, tuple)) and pair
            ],
        }
    return out


def one_line(value):
    return yaml.safe_dump(value, default_flow_style=True, width=10**6).split("\n")[0]


def render(selected, old, names, text, data, descriptions=None, history_levels=None):
    # 防御: render には検証済み ID しか渡さない（万一のときはここでも止める）
    for eid in selected:
        if not is_valid_entity_id(eid):
            raise SaveValidationError("render に未検証の entity_id が渡されました", [eid])
    # 既存ファイルの先頭コメントを引き継ぐ
    header = []
    for line in text.splitlines():
        if line.startswith("entities:"):
            break
        header.append(line)
    out = header or [DEFAULT_HEADER.rstrip()]
    out.append("entities:")
    for eid in selected:
        e = old.get(eid, {})
        out.append(f"  - entity_id: {eid}")
        name = re.sub(r"\s+", " ", names.get(eid) or "").strip()
        if name:
            out.append(f"    # {name}")
        # 説明はコメントではなく description の値として書く（get_entity_catalog で Muse に渡る）。
        # UI から送られた値を優先し、無ければ既存ファイルの値を引き継ぐ。
        desc = clean_description((descriptions or {}).get(eid, e.get("description")))
        if desc:
            dumped = yaml.safe_dump(
                {"description": desc}, allow_unicode=True, width=10**6
            ).rstrip()
            for ln in dumped.splitlines():
                out.append("    " + ln)
        # area は書かない（v0.3.0 で廃止）: 正本は HA 本体の Area 設定で、
        # カタログに残っている旧 area: は保存時に落とす。
        tags = e.get("tags") or []
        out.append("    tags: " + yaml.safe_dump(tags, default_flow_style=True, width=10**6).strip())
        # 履歴（証拠レイヤー）: level が off 以外のときだけ history: を値として書く。
        # UI から送られた level を優先し、無ければ既存ファイルの値を引き継ぐ。
        # 既存の history.attributes（許可属性リスト）はそのまま保持する。
        old_hist = e.get("history") if isinstance(e.get("history"), dict) else {}
        level = clean_history_level((history_levels or {}).get(eid, old_hist.get("level")))
        if level != "off":
            out.append("    history:")
            out.append(f"      level: {level}")
            attrs = old_hist.get("attributes")
            if isinstance(attrs, list) and attrs:
                out.append("      attributes: " + yaml.safe_dump(attrs, default_flow_style=True, width=10**6).strip())
        for k, v in e.items():  # area/tags/description/history 以外の独自キーも保持
            if k in ("entity_id", "area", "tags", "description", "history"):
                continue
            for ln in yaml.safe_dump({k: v}, allow_unicode=True).splitlines():
                out.append("    " + ln)
    extras = {k: v for k, v in data.items() if k != "entities"}
    if extras:
        out.append(yaml.safe_dump(extras, allow_unicode=True).rstrip())
    return "\n".join(out) + "\n"


async def index(request):
    with open("/index.html", encoding="utf-8") as f:
        return web.Response(text=f.read(), content_type="text/html")


async def entities(request):
    names = await fetch_names()
    _, data = load_raw()
    old = old_entities(data)
    ids = sorted(set(names) | set(old))
    org = await fetch_org(ids)
    return web.json_response(
        {
            "path": PATH,
            "warn_domains": WARN_DOMAINS,
            "history_full_warn_domains": HISTORY_FULL_WARN_DOMAINS,
            "history_privacy_warn_domains": HISTORY_PRIVACY_WARN_DOMAINS,
            "selected": sorted(old),
            "entities": [
                {
                    "id": i,
                    "name": names.get(i, ""),
                    "missing": i not in names,
                    "description": clean_description(old.get(i, {}).get("description")),
                    "history": entity_history_level(old.get(i, {})),
                    # HA 本体由来の所属情報（読み取り専用。このエディタでは変更できない）
                    "area": org.get(i, {}).get("area"),
                    "area_id": org.get(i, {}).get("area_id"),
                    "floor_id": org.get(i, {}).get("floor_id"),
                    "floor_name": org.get(i, {}).get("floor_name"),
                    "labels": org.get(i, {}).get("labels", []),
                }
                for i in ids
            ],
        }
    )


async def save(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "リクエストボディが JSON ではありません"},
                                 status=400)
    names = await fetch_names()
    text, data = load_raw()
    known_ids = set(names) | set(old_entities(data))
    try:
        selected, descriptions, history_levels = validate_save_payload(body, known_ids)
    except SaveValidationError as e:
        return web.json_response(
            {"ok": False, "error": str(e), "invalid": e.invalid}, status=400)
    content = render(selected, old_entities(data), names, text, data, descriptions, history_levels)
    yaml.safe_load(content)  # 書く前に壊れていないか検証
    try:
        mirror_warning = write_catalog(content)
    except CatalogPathError as e:
        return web.json_response(
            {"ok": False,
             "error": f"catalog_path が許可範囲外のため保存できません（catalog_path not allowed）: {e}"},
            status=500)
    result = {"ok": True, "count": len(selected)}
    if mirror_warning:
        result["mirror_warning"] = mirror_warning
    return web.json_response(result)


app = web.Application(client_max_size=MAX_BODY_SIZE)
app.add_routes([web.get("/", index), web.get("/api/entities", entities), web.post("/api/save", save)])


async def _sync_mirror_on_startup(_app):
    sync_mirror()


if hasattr(app, "on_startup"):
    app.on_startup.append(_sync_mirror_on_startup)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=8099)
