"""Claude Code (PreToolUse) / Codex (PermissionRequest) のフック: aws-mcp の `aws___run_script` のガード。

`aws___run_script` は Python スクリプトを実行する。スクリプトが AWS に届くのは
`await call_boto3(service_name=..., operation_name=..., region_name=..., params=...)`
だけ。スクリプトの文面を読み、次のルールで判定する。

    スクリプトの中身                                              判定
    表 (READ_ONLY_OPERATIONS) の参照系 API だけを呼ぶ              allow (確認なし)
    API を呼ばず、許可リストの名前・構文だけで書かれている         allow (確認なし)
    上記以外                                                     何も出力しない (通常の許可フロー)

このフックは ask も deny も返さない。迷うものはすべて「何も出力しない」にして、確認
ダイアログに任せる。ダイアログが 1 回増えるだけで済むので、誤りは必ずこちら側に倒す。
許可は閉じた世界で決める。許可リストにあるものだけが通る。

判定の順番 (最初に外れたルールのラベルを返す):
  size       50,000 文字を超える
  parse      Python として解析できない
  node       許可リスト以外の構文 (class、match など)
  import     許可リスト以外のモジュールの import、`from m import *`、相対 import
  name       危険な組み込み名 (getattr、eval、open など)、`__` で始まる名前、
             `call_boto3` の呼び出し以外の使い方、未知のグローバル名、
             `type(式).__name__` 以外の `type` の使い方。束縛 (代入や引数、関数名) も
             同じ名前では使えない。スコープは見ない (`if False: eval = None` で偽装
             できないようにする)
  attribute  許可リスト以外の属性、属性への代入・削除、`式.__class__.__name__` 以外の
             `__class__` の使い方。`type` と `__class__` をこの形に絞るので、スクリプトは
             クラスを作れない。`str.format` / `format_map` は書式文字列の中で属性を
             たどれるので、許可リストに入れない
  string     文字列定数に `call_boto3` を含む (文字列評価への備え)
  call       `call_boto3` の呼び出しの形 (位置引数、`**`、未知のキーワード、
             service_name / operation_name が文字列リテラルでない)
  operation  (service, operation) の組が表にない。秘密の値、環境変数、オブジェクトの
             中身を返す参照 (Lambda の設定、Secrets Manager、SSM パラメータの値、
             S3 の GetObject など) は表に入れていない

呼び出し元:
  Claude Code  PreToolUse        allow を `permissionDecision` で返す
  Codex        PermissionRequest allow を `decision.behavior` で返す
どちらも、入力の形が想定と違うとき (`tool_input` に `code` 以外のキーがあるときを含む。
ツールの引数が増えると、実行される内容が変わりうる)、判定できないとき、このフック
自身が失敗したときは、何も出力せず終了コード 0 で終わる (exit 2 は呼び出しを止めて
しまう)。

見えないもの (このフックでは防げない):
  * サンドボックスが最初から持つ未公開のグローバル名を、同じ名前を死んだコードで束縛した
    うえで呼ぶこと。危険な組み込み名と `__` で始まる名前は name ルールで閉じているが、
    それ以外の未知のグローバル名は、属性の許可リストで届く先を絞っているだけで、直接
    呼ぶことはできてしまう。
  * 表の API は名前だけで信頼している。AWS が許可済みの接頭辞 (`Describe*` や `List*`) の
    下に書き込みの API を足すと、通ってしまう。
  * スクリプトがどの AWS アカウントに届くか。MCP のログインで使えるアカウントなら、
    参照はどれでも通る。
  * ツールの名前は末尾 (`aws___run_script`) だけで見分けている。同じ名前のツールを出す
    別の MCP サーバーがあっても、同じルールで判定される。
  * 名前と属性の許可リストは、このフックを動かす Python に対して確かめたもの。サンド
    ボックスの Python が違うと、同じ名前が別のものを指すことがある。
  * このフックは、判定をだまそうとして書かれたスクリプトに対する安全の境界ではない。
    ふつうの参照だけのスクリプトが確認を省けるようにして、それ以外は必ず人の目に
    触れるようにするためのもの。

標準ライブラリだけで動き、ファイルは読まない (標準入力だけ)。スクリプトは解析するだけで、
実行はしない。使い方とテスト:
    python3 .claude/hooks/aws_mcp_guard.py            # フック (標準入力に JSON)
    python3 .claude/hooks/aws_mcp_guard.py --explain  # 標準入力のスクリプトを判定して 1 行で表示
    python3 -m unittest discover -s .claude/hooks -p 'test_*.py' -v
"""

from __future__ import annotations

import ast
import builtins
import collections
import datetime
import io
import json
import re
import sys
from typing import NamedTuple

MAX_CODE_LENGTH = 50_000
TOOL_NAME_SUFFIX = "aws___run_script"
CALL_BOTO3 = "call_boto3"
# 理由や許可の文字列に並べる項目の上限
MAX_LISTED = 8


class Verdict(NamedTuple):
    allowed: bool
    rule: str  # 許可なら "ok"。外れたルールなら上の判定の順番にあるラベル
    reason: str


# サンドボックスが最初から import しているモジュール
ALLOWED_MODULES = frozenset(
    {
        "asyncio",
        "collections",
        "csv",
        "dataclasses",
        "datetime",
        "decimal",
        "enum",
        "fractions",
        "functools",
        "itertools",
        "json",
        "math",
        "re",
        "statistics",
        "string",
        "time",
        "typing",
        "uuid",
    }
)

# サンドボックスが最初から持っている名前 (call_boto3 は別に扱う)
SANDBOX_NAMES = frozenset({"ClientError", "StringIO", "BytesIO"})

# BaseException を継ぐクラスはすべて許す。組み込みの一覧から作る (Python のバージョンで変わるため)
_EXCEPTION_BUILTINS = frozenset(
    name
    for name in dir(builtins)
    if isinstance(getattr(builtins, name), type)
    and issubclass(getattr(builtins, name), BaseException)
)

SAFE_BUILTINS = (
    frozenset(
        {
            "abs",
            "all",
            "any",
            "ascii",
            "bin",
            "bool",
            "bytearray",
            "bytes",
            "callable",
            "chr",
            "dict",
            "divmod",
            "enumerate",
            "filter",
            "float",
            "format",
            "frozenset",
            "hasattr",
            "hash",
            "hex",
            "id",
            "int",
            "isinstance",
            "issubclass",
            "iter",
            "len",
            "list",
            "map",
            "max",
            "min",
            "next",
            "oct",
            "ord",
            "pow",
            "print",
            "range",
            "repr",
            "reversed",
            "round",
            "set",
            "slice",
            "sorted",
            "str",
            "sum",
            "tuple",
            "type",
            "zip",
        }
    )
    | _EXCEPTION_BUILTINS
)

# 組み込み名のうち安全でないものと、サンドボックスの外の世界に届く名前。束縛も禁止
FORBIDDEN_NAMES = (frozenset(dir(builtins)) - SAFE_BUILTINS) | {
    "aws_mcp",
    "boto3",
    "botocore",
}

_DATA_TYPES = (
    str,
    bytes,
    bytearray,
    int,
    float,
    list,
    tuple,
    dict,
    set,
    frozenset,
    datetime.datetime,
    datetime.date,
    datetime.time,
    datetime.timedelta,
    datetime.timezone,
    collections.Counter,
    collections.defaultdict,
    collections.deque,
    collections.OrderedDict,
    io.StringIO,
    io.BytesIO,
    re.Match,
    re.Pattern,
)

# str.format / str.format_map は、書式文字列の中に書いた属性 (`"{0.__globals__}"`) をたどる。
# 属性の許可リストを素通りするので、データ型の名前から拾っても外す
UNSAFE_FORMAT_ATTRS = frozenset({"format", "format_map"})

# データ型のメソッドや属性と同じ名前は、どのオブジェクトに対しても許す。
# モジュールの奥 (sys、os、subprocess など) や、関数・フレームの内部に届く名前は、ここに無い。
# `__class__` は `式.__class__.__name__` の形だけ、`type` は `type(式).__name__` の形だけ許す
# (check_attributes と check_names)。それ以外の形だとクラスを作れてしまう
SAFE_ATTRS = (
    frozenset(
        name for typ in _DATA_TYPES for name in dir(typ) if not name.startswith("_")
    )
    | frozenset(
        {
            # asyncio
            "gather",
            "sleep",
            "Semaphore",
            "wait_for",
            # json
            "loads",
            "dumps",
            "JSONDecodeError",
            # datetime
            "datetime",
            "timedelta",
            "timezone",
            "UTC",
            # collections
            "Counter",
            "defaultdict",
            "deque",
            "OrderedDict",
            # re
            "compile",
            "escape",
            "IGNORECASE",
            "MULTILINE",
            "DOTALL",
            # time
            "monotonic",
            "perf_counter",
            # itertools
            "chain",
            "from_iterable",
            "groupby",
            "islice",
            "product",
            "zip_longest",
            "accumulate",
            # math, statistics
            "ceil",
            "floor",
            "sqrt",
            "mean",
            "median",
            # 例外
            "response",
            "args",
            # type(x).__name__ と x.__class__.__name__
            "__name__",
            "__class__",
        }
    )
) - UNSAFE_FORMAT_ATTRS

# 構文の許可リスト。クラス名の文字列で比べる (Python のバージョンで無いクラスがあるため)
ALLOWED_NODE_NAMES = frozenset(
    [
        "Module",
        "Expr",
        "Assign",
        "AugAssign",
        "AnnAssign",
        "NamedExpr",
        "Return",
        "Pass",
        "Break",
        "Continue",
        "If",
        "For",
        "AsyncFor",
        "While",
        "Try",
        "ExceptHandler",
        "Raise",
        "Assert",
        "With",
        "AsyncWith",
        "withitem",
        "FunctionDef",
        "AsyncFunctionDef",
        "Lambda",
        "arguments",
        "arg",
        "Import",
        "ImportFrom",
        "alias",
        "Global",
        "Nonlocal",
        "Delete",
        "Await",
        "Call",
        "keyword",
        "Attribute",
        "Subscript",
        "Slice",
        "Starred",
        "Name",
        "Constant",
        "JoinedStr",
        "FormattedValue",
        "List",
        "Tuple",
        "Set",
        "Dict",
        "ListComp",
        "SetComp",
        "DictComp",
        "GeneratorExp",
        "comprehension",
        "BoolOp",
        "BinOp",
        "UnaryOp",
        "Compare",
        "IfExp",
        "Yield",
        "YieldFrom",
    ]
)
ALLOWED_NODE_BASES = (
    ast.expr_context,
    ast.operator,
    ast.unaryop,
    ast.cmpop,
    ast.boolop,
)

# 確認なしで通す参照系の API。秘密の値、環境変数、オブジェクトの中身を返すものは入れない。
# 末尾が * の項目は前方一致
READ_ONLY_OPERATIONS = {
    # .claude/settings.json の allow にある AWS CLI と同じ範囲
    "sts": ("GetCallerIdentity",),
    "cloudformation": ("Describe*", "List*", "GetTemplate*"),
    "logs": ("Describe*", "FilterLogEvents"),
    "cloudwatch": ("DescribeAlarms", "GetMetric*", "ListMetrics"),
    "ssm": (
        "DescribeInstanceInformation",
        "ListCommands",
        "ListCommandInvocations",
    ),
    "iam": ("List*", "GetRole", "GetRolePolicy", "GetPolicy", "GetPolicyVersion"),
    # 過去の run_script で使われた、メタデータだけを返す参照
    "lambda": (
        "ListLayers",
        "ListLayerVersions",
        "GetLayerVersion",
        "GetAccountSettings",
    ),
    "cloudtrail": ("LookupEvents",),
    "s3": ("HeadObject", "GetBucketLocation"),
    "stepfunctions": ("ListStateMachines", "ListExecutions"),
}

CALL_KEYWORDS = frozenset({"service_name", "operation_name", "region_name", "params"})


def is_read_only(service: str, operation: str) -> bool:
    """(service, operation) が表にあるか。大文字小文字は区別し、正規化しない。"""
    for entry in READ_ONLY_OPERATIONS.get(service, ()):
        if entry.endswith("*"):
            if operation.startswith(entry[:-1]):
                return True
        elif operation == entry:
            return True
    return False


def listed(items: list[str] | set[str], *, ordered: bool = False) -> str:
    """重複を除いて並べる。MAX_LISTED を超えたぶんは「ほか N 件」にする。"""
    unique = list(dict.fromkeys(items)) if ordered else sorted(set(items))
    shown = ", ".join(unique[:MAX_LISTED])
    rest = len(unique) - MAX_LISTED
    return f"{shown} ほか {rest} 件" if rest > 0 else shown


def calls_to(nodes: list[ast.AST], name: str) -> list[ast.Call]:
    """`name(...)` の形の呼び出しを、行の順に返す。"""
    return sorted(
        (
            node
            for node in nodes
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == name
        ),
        key=lambda call: (call.lineno, call.col_offset),
    )


def keyword_value(call: ast.Call, key: str) -> ast.expr | None:
    return next((kw.value for kw in call.keywords if kw.arg == key), None)


def bound_names(nodes: list[ast.AST]) -> set[str]:
    """スクリプトが束縛する名前すべて。スコープは見ない。"""
    bound: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bound.add(node.name)
        elif isinstance(node, ast.alias):
            bound.add(node.asname or node.name.split(".")[0])
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            bound.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
    return bound


def parent_map(nodes: list[ast.AST]) -> dict[int, ast.AST]:
    """{id(子): 親}。ctx のように共有されるノードの親は当てにしない。"""
    return {id(child): node for node in nodes for child in ast.iter_child_nodes(node)}


def is_dunder_name_of(node: ast.AST, parents: dict[int, ast.AST]) -> bool:
    """node が `node.__name__` の値の部分か。"""
    parent = parents.get(id(node))
    return (
        isinstance(parent, ast.Attribute)
        and parent.value is node
        and parent.attr == "__name__"
    )


def is_type_name_use(name: ast.Name, parents: dict[int, ast.AST]) -> bool:
    """`type(式).__name__` の `type` か。引数は位置引数 1 つで、`*` もキーワードも無い。"""
    call = parents.get(id(name))
    if not (isinstance(call, ast.Call) and call.func is name):
        return False
    if len(call.args) != 1 or isinstance(call.args[0], ast.Starred) or call.keywords:
        return False
    return is_dunder_name_of(call, parents)


def check_nodes(nodes: list[ast.AST]) -> str | None:
    bad = {
        type(node).__name__
        for node in nodes
        if not isinstance(node, ALLOWED_NODE_BASES)
        and type(node).__name__ not in ALLOWED_NODE_NAMES
    }
    return f"許可していない構文です: {listed(bad)}" if bad else None


def check_imports(nodes: list[ast.AST]) -> str | None:
    bad: list[str] = []
    for node in nodes:
        if isinstance(node, ast.Import):
            bad += [a.name for a in node.names if a.name not in ALLOWED_MODULES]
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or node.module not in ALLOWED_MODULES:
                bad.append("." * node.level + (node.module or ""))
            else:
                bad += [
                    f"{node.module}.{a.name}"
                    for a in node.names
                    if a.name not in SAFE_ATTRS
                ]
    return f"許可していない import です: {listed(bad)}" if bad else None


def check_names(nodes: list[ast.AST]) -> str | None:
    bound = bound_names(nodes)
    names = [node for node in nodes if isinstance(node, ast.Name)]
    identifiers = bound | {name.id for name in names}
    # 3a. `__` で始まる名前
    dunder = {i for i in identifiers if i.startswith("__")}
    if dunder:
        return f"`__` で始まる名前は使えません: {listed(dunder)}"
    # 3b. 禁止する名前。束縛 (代入、引数、関数名など) も同じ名前では使えない
    forbidden = identifiers & FORBIDDEN_NAMES
    if forbidden:
        return f"使えない名前です (束縛も不可): {listed(forbidden)}"
    # 3c. call_boto3 は、呼び出しの関数位置の Name としてだけ現れてよい
    call_funcs = {id(call.func) for call in calls_to(nodes, CALL_BOTO3)}
    if CALL_BOTO3 in bound or any(
        name.id == CALL_BOTO3 and id(name) not in call_funcs for name in names
    ):
        return (
            f"{CALL_BOTO3} は `{CALL_BOTO3}(...)` の呼び出し以外の形では使えません"
            " (代入、引数、別名、再定義など)"
        )
    # 3d. 読み込む名前は、組み込み・モジュール・サンドボックス・スクリプトの束縛のどれか
    known = SAFE_BUILTINS | ALLOWED_MODULES | SANDBOX_NAMES | bound | {CALL_BOTO3}
    unknown = {
        name.id
        for name in names
        if isinstance(name.ctx, ast.Load) and name.id not in known
    }
    if unknown:
        return f"未知のグローバル名です: {listed(unknown)}"
    # 3e. type は `type(式).__name__` の形だけ。それ以外の形はクラスを作れてしまう
    parents = parent_map(nodes)
    bad_type = [
        name
        for name in names
        if name.id == "type" and not is_type_name_use(name, parents)
    ]
    if bad_type or "type" in bound:
        where = [f"行 {name.lineno}" for name in bad_type] or ["束縛"]
        return (
            "type は `type(式).__name__` の形だけ使えます (束縛も不可): "
            f"{listed(where, ordered=True)}"
        )
    return None


def check_attributes(nodes: list[ast.AST]) -> str | None:
    parents = parent_map(nodes)
    bad: list[str] = []
    for node in nodes:
        if not isinstance(node, ast.Attribute):
            continue
        if not isinstance(node.ctx, ast.Load):
            bad.append(f".{node.attr} (代入・削除)")
        elif node.attr not in SAFE_ATTRS:
            bad.append(f".{node.attr}")
        elif node.attr == "__class__" and not is_dunder_name_of(node, parents):
            # クラスそのものを取り出せると、クラスを作れてしまう
            bad.append(".__class__ (`式.__class__.__name__` の形だけ使えます)")
    return f"許可していない属性です: {listed(bad)}" if bad else None


def check_strings(nodes: list[ast.AST]) -> str | None:
    for node in nodes:
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and CALL_BOTO3 in node.value
        ):
            return f"文字列に {CALL_BOTO3} を含んでいます (文字列評価への備え)"
    return None


def literal_str(call: ast.Call, key: str) -> str | None:
    """キーワード引数が文字列リテラルならその値。無い・リテラルでないなら None。"""
    value = keyword_value(call, key)
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value
    return None


def call_problem(call: ast.Call) -> str | None:
    """call_boto3 の呼び出しの形の問題。なければ None。"""
    if call.args:
        return "位置引数があります"
    keys = [kw.arg for kw in call.keywords]
    if None in keys:
        return "** 引数があります"
    unknown = {key for key in keys if key not in CALL_KEYWORDS}
    if unknown:
        return f"未知のキーワード引数があります: {listed(unknown)}"
    if len(keys) != len(set(keys)):
        return "同じキーワード引数が重複しています"
    for key in ("service_name", "operation_name"):
        if keyword_value(call, key) is None:
            return f"{key} がありません"
        if literal_str(call, key) is None:
            return f"{key} が文字列リテラルではありません"
    return None


def literal_pair(call: ast.Call) -> tuple[str, str]:
    """check_calls を通った呼び出しの (service, operation)。"""
    return (
        literal_str(call, "service_name") or "",
        literal_str(call, "operation_name") or "",
    )


def format_pairs(pairs: list[tuple[str, str]]) -> str:
    return listed([f"{service}:{operation}" for service, operation in pairs])


def check_calls(nodes: list[ast.AST]) -> str | None:
    problems = []
    for call in calls_to(nodes, CALL_BOTO3):
        problem = call_problem(call)
        if problem:
            problems.append(f"{problem} (行 {call.lineno})")
    if problems:
        return (
            f"{CALL_BOTO3} の呼び出しの形が許可されていません: "
            f"{listed(problems, ordered=True)}"
        )
    return None


def check_operations(nodes: list[ast.AST]) -> str | None:
    pairs = [literal_pair(call) for call in calls_to(nodes, CALL_BOTO3)]
    bad = [pair for pair in pairs if not is_read_only(*pair)]
    return f"参照系の表にない API です: {format_pairs(bad)}" if bad else None


# 判定の順番。最初に外れたルールのラベルを返す
CHECKS = (
    ("node", check_nodes),
    ("import", check_imports),
    ("name", check_names),
    ("attribute", check_attributes),
    ("string", check_strings),
    ("call", check_calls),
    ("operation", check_operations),
)


def judge(code: str) -> Verdict:
    """スクリプトが、表の参照系 API だけに限られると言えるかを判定する。"""
    if len(code) > MAX_CODE_LENGTH:
        return Verdict(
            False,
            "size",
            f"スクリプトが長すぎます: {len(code)} 文字 (上限 {MAX_CODE_LENGTH} 文字)",
        )
    try:
        tree = compile(
            code,
            "<run_script>",
            "exec",
            ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
        )
    except (Exception, RecursionError, MemoryError) as exc:
        return Verdict(
            False, "parse", f"Python として解析できません: {type(exc).__name__}"
        )
    nodes = list(ast.walk(tree))
    for rule, check in CHECKS:
        reason = check(nodes)
        if reason:
            return Verdict(False, rule, reason)
    pairs = [literal_pair(call) for call in calls_to(nodes, CALL_BOTO3)]
    if not pairs:
        return Verdict(True, "ok", "AWS の API を呼ばないスクリプトです")
    return Verdict(
        True, "ok", f"参照系の API だけを呼ぶスクリプトです: {format_pairs(pairs)}"
    )


def hook_output(payload: object) -> dict | None:
    """フックの入力から出力 (JSON になる dict) を作る。何も出さないときは None。"""
    if not isinstance(payload, dict):
        return None
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_name, str) or not tool_name.endswith(TOOL_NAME_SUFFIX):
        return None
    # code 以外のキーがあるときは判定しない (ツールの引数が増えると、実行される内容が変わりうる)
    if not isinstance(tool_input, dict) or set(tool_input) != {"code"}:
        return None
    code = tool_input.get("code")
    if not isinstance(code, str):
        return None
    verdict = judge(code)
    if not verdict.allowed:
        return None
    event = payload.get("hook_event_name")
    if event == "PreToolUse":
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "permissionDecisionReason": verdict.reason,
            }
        }
    if event == "PermissionRequest":
        return {
            "hookSpecificOutput": {
                "hookEventName": "PermissionRequest",
                "decision": {"behavior": "allow"},
            }
        }
    return None


def explain(code: str) -> str:
    """`--explain` が表示する 1 行。"""
    try:
        verdict = judge(code)
    except (Exception, RecursionError, MemoryError) as exc:
        return f"prompt: [internal] ガードの内部エラー: {type(exc).__name__}"
    if verdict.allowed:
        return f"allow: {verdict.reason}"
    return f"prompt: [{verdict.rule}] {verdict.reason}"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        if "--explain" in args:
            print(explain(sys.stdin.read()))
        else:
            output = hook_output(json.load(sys.stdin))
            if output is not None:
                print(json.dumps(output, ensure_ascii=False))
    except (Exception, RecursionError, MemoryError):
        return 0  # 失敗は「何も出力しない」に倒す。exit 2 にはしない
    return 0


if __name__ == "__main__":
    sys.exit(main())
