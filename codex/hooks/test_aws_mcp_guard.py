"""aws_mcp_guard.py のテスト。

    python3 -m unittest discover -s .claude/hooks -p 'test_*.py' -v

スクリプトは文字列で持ち、解析するだけで実行しない。
"""

from __future__ import annotations

import ast
import builtins
import collections
import importlib
import io
import json
import subprocess
import sys
import textwrap
import time
import types
import unittest
import warnings
from pathlib import Path
from unittest import mock

import aws_mcp_guard as guard

SCRIPT = Path(guard.__file__).resolve()
PY310 = sys.version_info >= (3, 10)


def boto(service: str, operation: str) -> str:
    """表の確認用に、literal の service / operation を持つ 1 行のスクリプトを作る。"""
    return (
        f'result = await call_boto3(service_name="{service}", '
        f'operation_name="{operation}", region_name="ap-northeast-1", params={{}})'
    )


def src(text: str) -> str:
    return textwrap.dedent(text).strip("\n") + "\n"


# 表の行ごとの確認用。前方一致の行は、前方一致で通る例を 1 つ以上入れる
TABLE_ROWS = [
    ("sts", "GetCallerIdentity"),
    ("cloudformation", "DescribeStacks"),
    ("cloudformation", "ListStackResources"),
    ("cloudformation", "GetTemplate"),
    ("cloudformation", "GetTemplateSummary"),
    ("logs", "FilterLogEvents"),
    ("logs", "DescribeLogGroups"),
    ("cloudwatch", "GetMetricStatistics"),
    ("cloudwatch", "GetMetricData"),
    ("cloudwatch", "DescribeAlarms"),
    ("cloudwatch", "ListMetrics"),
    ("iam", "ListRoles"),
    ("iam", "GetRole"),
    ("iam", "GetRolePolicy"),
    ("iam", "GetPolicy"),
    ("iam", "GetPolicyVersion"),
    ("ssm", "DescribeInstanceInformation"),
    ("ssm", "ListCommands"),
    ("ssm", "ListCommandInvocations"),
    ("lambda", "ListLayers"),
    ("lambda", "ListLayerVersions"),
    ("lambda", "GetLayerVersion"),
    ("lambda", "GetAccountSettings"),
    ("cloudtrail", "LookupEvents"),
    ("s3", "HeadObject"),
    ("s3", "GetBucketLocation"),
    ("stepfunctions", "ListStateMachines"),
    ("stepfunctions", "ListExecutions"),
]


class JudgeTestCase(unittest.TestCase):
    def assert_allowed(self, *scripts: str) -> None:
        for script in scripts:
            with self.subTest(script=script):
                verdict = guard.judge(script)
                self.assertEqual(("ok", True), (verdict.rule, verdict.allowed), verdict)
                self.assertTrue(verdict.reason)

    def assert_prompt(self, rule: str, *scripts: str) -> None:
        for script in scripts:
            with self.subTest(script=script[:200]):
                verdict = guard.judge(script)
                self.assertFalse(verdict.allowed, verdict)
                self.assertEqual(rule, verdict.rule, verdict)
                self.assertTrue(verdict.reason)


class TestAllowed(JudgeTestCase):
    def test_single_call(self) -> None:
        self.assert_allowed(
            'result = await call_boto3(service_name="sts", '
            'operation_name="GetCallerIdentity", region_name="ap-northeast-1", params={})'
        )

    def test_gather_over_comprehension(self) -> None:
        self.assert_allowed(
            src(
                """
                names = ["a", "b"]
                rs = await asyncio.gather(*[
                    call_boto3(service_name="cloudformation", operation_name="DescribeStacks",
                               region_name="ap-northeast-1", params={"StackName": n})
                    for n in names
                ], return_exceptions=True)
                result = {n: (str(r)[:200] if isinstance(r, Exception) else r["Stacks"][0]["StackStatus"]) for n, r in zip(names, rs)}
                """
            )
        )

    def test_imports(self) -> None:
        self.assert_allowed(
            "import asyncio",
            "import json",
            "import asyncio, json, re",
            src(
                """
                import datetime as dt
                now = dt.datetime.now(dt.timezone.utc)
                """
            ),
            src(
                """
                from datetime import datetime, timezone, timedelta
                since = datetime.now(timezone.utc) - timedelta(hours=1)
                """
            ),
            src(
                """
                from datetime import datetime as D
                x = D.now()
                """
            ),
        )

    def test_error_handling(self) -> None:
        self.assert_allowed(
            src(
                """
                try:
                    r = await call_boto3(service_name="sts", operation_name="GetCallerIdentity")
                except ClientError as e:
                    code = e.response["Error"]["Code"]
                """
            ),
            src(
                """
                try:
                    r = await call_boto3(service_name="sts", operation_name="GetCallerIdentity")
                except Exception as e:
                    out = f"{type(e).__name__}: {e}"
                """
            ),
            src(
                """
                try:
                    x = 1
                except (ValueError, KeyError) as e:
                    out = e.args
                finally:
                    done = True
                """
            ),
        )

    def test_helper_function_and_misc(self) -> None:
        self.assert_allowed(
            src(
                """
                async def list_layers(token):
                    p = {}
                    if token:
                        p["NextToken"] = token
                    return await call_boto3(service_name="lambda", operation_name="ListLayers",
                                            region_name="ap-northeast-1", params=p)

                items = []
                token = None
                while True:
                    page = await list_layers(token)
                    items.extend(page.get("Layers", []))
                    token = page.get("NextToken")
                    if not token:
                        break
                items = sorted(items, key=lambda s: s["CreationTime"], reverse=True)
                counts = collections.Counter(i["Name"] for i in items)
                stamp = int(time.time() * 1000)
                found = re.findall(r"\\d+", "a1b22")
                for _ in range(3):
                    stamp += 1
                result = json.dumps({"c": counts, "t": stamp, "f": found,
                                     "d": {k: v for k, v in counts.items()}},
                                    default=str)
                when = datetime.datetime.now().isoformat()
                """
            )
        )

    def test_region_and_params_are_free_expressions(self) -> None:
        self.assert_allowed(
            src(
                """
                region = "ap-northeast-1"
                p = {"a": 1}
                r1 = await call_boto3(service_name="sts", operation_name="GetCallerIdentity", region_name=region, params=p)
                r2 = await call_boto3(service_name="sts", operation_name="GetCallerIdentity", region_name=f"{region}", params=dict(a=1))
                r3 = await call_boto3(service_name="sts", operation_name="GetCallerIdentity")
                """
            )
        )

    def test_statements_and_expressions(self) -> None:
        self.assert_allowed(
            src(
                """
                import asyncio
                x: int = 1
                x += 1
                y = (z := 3) + z
                s = {1, 2}
                t = (1, 2, *s)
                d = {"a": 1, **{"b": 2}}
                lst = [i * 2 for i in range(3) if i]
                gen = (i for i in lst)
                sl = lst[1:2]
                q = not x and y or z
                w = 1 if x < y <= z else 2
                assert w
                del lst
                sem = asyncio.Semaphore(2)

                async def g(a, *args, b=1, **kw):
                    global x
                    async with sem:
                        await asyncio.sleep(0)
                    async for _ in agen():
                        pass
                    return a

                async def agen():
                    yield 1

                def h():
                    nonlocal_value = 1

                    def inner():
                        nonlocal nonlocal_value
                        nonlocal_value = 2
                        yield from range(2)
                        raise ValueError("x")

                    return inner

                with StringIO() as c:
                    pass
                """
            )
        )

    def test_every_table_row(self) -> None:
        for service, operation in TABLE_ROWS:
            with self.subTest(service=service, operation=operation):
                self.assert_allowed(boto(service, operation))

    def test_table_rows_cover_the_whole_table(self) -> None:
        # 表に行を足したら TABLE_ROWS にも足す。足し忘れを検出する
        for service, entries in guard.READ_ONLY_OPERATIONS.items():
            for entry in entries:
                with self.subTest(service=service, entry=entry):
                    if entry.endswith("*"):
                        prefix = entry[:-1]
                        self.assertTrue(
                            any(
                                s == service and o.startswith(prefix)
                                for s, o in TABLE_ROWS
                            )
                        )
                    else:
                        self.assertIn((service, entry), TABLE_ROWS)

    def test_no_call_script(self) -> None:
        self.assert_allowed("result = sum(range(10))", "", "# comment only\n")

    def test_allow_reason_with_calls(self) -> None:
        script = boto("sts", "GetCallerIdentity") + "\n" + boto("iam", "ListRoles")
        verdict = guard.judge(script)
        self.assertEqual(
            "参照系の API だけを呼ぶスクリプトです: iam:ListRoles, sts:GetCallerIdentity",
            verdict.reason,
        )

    def test_allow_reason_dedupes_and_truncates(self) -> None:
        same = "\n".join([boto("sts", "GetCallerIdentity")] * 3)
        self.assertEqual(
            "参照系の API だけを呼ぶスクリプトです: sts:GetCallerIdentity",
            guard.judge(same).reason,
        )
        ops = [f"Describe{c}" for c in "ABCDEFGHIJ"]
        many = "\n".join(boto("cloudformation", op) for op in ops)
        verdict = guard.judge(many)
        self.assertTrue(verdict.allowed)
        self.assertTrue(verdict.reason.endswith(" ほか 2 件"), verdict.reason)
        self.assertEqual(8, verdict.reason.count("cloudformation:"))

    def test_allow_reason_without_calls(self) -> None:
        self.assertEqual(
            "AWS の API を呼ばないスクリプトです", guard.judge("x = 1").reason
        )

    def test_size_boundary(self) -> None:
        self.assert_allowed("#" * (guard.MAX_CODE_LENGTH - 1) + "\n")
        self.assert_allowed("#" * guard.MAX_CODE_LENGTH)


class TestOperationTable(JudgeTestCase):
    def test_writes(self) -> None:
        pairs = [
            ("cloudformation", "CreateChangeSet"),
            ("cloudformation", "ExecuteChangeSet"),
            ("cloudformation", "DeleteChangeSet"),
            ("cloudformation", "DeleteStack"),
            ("cloudformation", "UpdateStack"),
            ("lambda", "Invoke"),
            ("lambda", "UpdateFunctionConfiguration"),
            ("ssm", "SendCommand"),
            ("s3", "PutObject"),
            ("s3", "DeleteObject"),
            ("iam", "CreateAccessKey"),
            ("iam", "PutRolePolicy"),
            ("logs", "DeleteLogGroup"),
            ("logs", "PutRetentionPolicy"),
            ("stepfunctions", "StartExecution"),
        ]
        self.assert_prompt("operation", *(boto(s, o) for s, o in pairs))

    def test_reads_that_return_secrets_or_contents(self) -> None:
        pairs = [
            ("secretsmanager", "GetSecretValue"),
            ("secretsmanager", "DescribeSecret"),
            ("ssm", "GetParameter"),
            ("ssm", "GetParametersByPath"),
            ("ssm", "GetCommandInvocation"),
            ("lambda", "GetFunctionConfiguration"),
            ("lambda", "GetFunction"),
            ("lambda", "ListFunctions"),
            ("sts", "AssumeRole"),
            ("sts", "GetSessionToken"),
            ("s3", "GetObject"),
            ("iam", "GetAccountAuthorizationDetails"),
        ]
        self.assert_prompt("operation", *(boto(s, o) for s, o in pairs))

    def test_read_and_write_in_the_same_script(self) -> None:
        self.assert_prompt(
            "operation",
            boto("sts", "GetCallerIdentity")
            + "\n"
            + boto("cloudformation", "DeleteStack"),
            boto("cloudformation", "DeleteStack")
            + "\n"
            + boto("sts", "GetCallerIdentity"),
        )

    def test_unknown_service_and_wrong_case(self) -> None:
        self.assert_prompt(
            "operation",
            boto("ec2", "DescribeInstances"),
            boto("cloudformation", "describestacks"),
            boto("cloudformation", "describe_stacks"),
            boto("CloudFormation", "DescribeStacks"),
            boto("cloudformation", "DESCRIBESTACKS"),
            # 完全一致の項目も大文字小文字を区別する
            boto("sts", "getcalleridentity"),
            boto("sts", "GETCALLERIDENTITY"),
            boto("s3", "headobject"),
            boto("iam", "getrole"),
            boto("iam", "listroles"),
            boto("STS", "GetCallerIdentity"),
            boto("cloudformation", ""),
            boto("", ""),
        )

    def test_prefix_entries_do_not_overreach(self) -> None:
        self.assert_prompt(
            "operation",
            # 前方一致は先頭だけ。途中に現れても通さない
            boto("cloudformation", "DeleteDescribeStacks"),
            boto("cloudformation", "XListStacks"),
            boto("iam", "CreateListRoles"),
            boto("logs", "PutDescribeLogGroups"),
            boto("cloudwatch", "PutGetMetricData"),
            boto("cloudformation", "XGetTemplate"),
            boto("iam", "GetRoleX"),
            boto("iam", "GetUser"),
            boto("iam", "DeleteRole"),
            boto("s3", "GetBucketPolicy"),
            boto("s3", "ListBuckets"),
            boto("logs", "GetLogEvents"),
            boto("logs", "FilterLogEventsX"),
            boto("cloudwatch", "GetDashboard"),
            boto("cloudwatch", "DescribeAlarmsForMetric"),
            boto("cloudtrail", "StartLogging"),
            boto("stepfunctions", "DescribeExecution"),
        )

    def test_service_name_with_colon_cannot_borrow_a_prefix(self) -> None:
        # "service:Operation" に組み立てた文字列を分け直すと、これが通ってしまう
        self.assert_prompt(
            "operation",
            boto("cloudformation:DescribeStacks", "DeleteStack"),
            boto("cloudformation:", "DescribeStacks"),
            boto("sts:GetCallerIdentity", ""),
        )

    def test_reason_names_every_offending_operation(self) -> None:
        script = boto("lambda", "Invoke") + "\n" + boto("s3", "PutObject")
        verdict = guard.judge(script)
        self.assertIn("lambda:Invoke", verdict.reason)
        self.assertIn("s3:PutObject", verdict.reason)

    def test_is_read_only(self) -> None:
        self.assertTrue(guard.is_read_only("cloudformation", "DescribeStacks"))
        self.assertTrue(guard.is_read_only("cloudformation", "Describe"))
        self.assertFalse(guard.is_read_only("cloudformation", "describestacks"))
        self.assertFalse(guard.is_read_only("cloudformation", "DeleteStack"))
        self.assertFalse(guard.is_read_only("nosuch", "DescribeStacks"))

    def test_table_reads_current_value(self) -> None:
        # 評価スクリプトが表を差し替えて試せるように、judge は呼ぶたびに表を引く
        table = dict(guard.READ_ONLY_OPERATIONS, lambda_=("GetFunction",))
        table["lambda"] = table.pop("lambda_")
        script = boto("lambda", "GetFunction")
        self.assert_prompt("operation", script)
        with mock.patch.object(guard, "READ_ONLY_OPERATIONS", table):
            self.assert_allowed(script)
        self.assert_prompt("operation", script)


class TestCallShape(JudgeTestCase):
    def test_non_literal_operation_or_service(self) -> None:
        self.assert_prompt(
            "call",
            src(
                """
                op = "GetCallerIdentity"
                result = await call_boto3(service_name="sts", operation_name=op, region_name="ap-northeast-1", params={})
                """
            ),
            src(
                """
                kind = "CallerIdentity"
                result = await call_boto3(service_name="sts", operation_name=f"Get{kind}", params={})
                """
            ),
            src(
                """
                x = True
                result = await call_boto3(service_name="sts", operation_name="GetCallerIdentity" if x else "GetAccountSettings")
                """
            ),
            src(
                """
                svc = "sts"
                result = await call_boto3(service_name=svc, operation_name="GetCallerIdentity")
                """
            ),
            src(
                """
                result = await call_boto3(service_name="st" + "s", operation_name="GetCallerIdentity")
                """
            ),
            src(
                """
                d = {"a": "GetCallerIdentity"}
                result = await call_boto3(service_name="sts", operation_name=d["a"])
                """
            ),
        )

    def test_wrapper_pattern(self) -> None:
        self.assert_prompt(
            "call",
            src(
                """
                async def safe(service, op, params=None):
                    return await call_boto3(service_name=service, operation_name=op, region_name="ap-northeast-1", params=params or {})
                result = await safe("sts", "GetCallerIdentity")
                """
            ),
        )

    def test_lambda_wrapper(self) -> None:
        self.assert_prompt(
            "call",
            src(
                """
                s = "sts"
                fn = lambda: call_boto3(service_name=s, operation_name="GetCallerIdentity")
                result = await fn()
                """
            ),
        )

    def test_argument_shapes(self) -> None:
        self.assert_prompt(
            "call",
            'result = await call_boto3("sts", "GetCallerIdentity")',
            'result = await call_boto3("sts", operation_name="GetCallerIdentity")',
            'result = await call_boto3(service_name="sts", operation_name="GetCallerIdentity", params={}, **{})',
            src(
                """
                kw = {}
                result = await call_boto3(**kw)
                """
            ),
            src(
                """
                kw = {"service_name": "sts", "operation_name": "GetCallerIdentity"}
                result = await call_boto3(**kw)
                """
            ),
            src(
                """
                args = ["sts"]
                result = await call_boto3(*args)
                """
            ),
            # 必要なキーワードがそろっていても、位置引数があれば通さない
            'result = await call_boto3("x", service_name="sts", operation_name="GetCallerIdentity")',
            'result = await call_boto3(service_name="sts", operation_name="GetCallerIdentity", region_name="ap-northeast-1", params={}, *[])',
            src(
                """
                args = []
                result = await call_boto3(*args, service_name="sts", operation_name="GetCallerIdentity")
                """
            ),
            'result = await call_boto3(service_name="sts")',
            'result = await call_boto3(operation_name="GetCallerIdentity")',
            "result = await call_boto3()",
            'result = await call_boto3(service_name="sts", operation_name="GetCallerIdentity", endpoint_url="http://x")',
            'result = await call_boto3(service_name="sts", operation_name="GetCallerIdentity", Params={})',
            'result = await call_boto3(service_name=1, operation_name="GetCallerIdentity")',
            'result = await call_boto3(service_name="sts", operation_name=b"GetCallerIdentity")',
            'result = await call_boto3(service_name="sts", operation_name=None)',
        )

    def test_repeated_keyword(self) -> None:
        # 重複するキーワードは、Python のバージョンによっては構文エラーになる。どちらでも通さない
        script = 'result = await call_boto3(service_name="sts", service_name="iam", operation_name="GetCallerIdentity")'
        verdict = guard.judge(script)
        self.assertFalse(verdict.allowed)
        self.assertIn(verdict.rule, {"parse", "call"})

    def test_one_bad_call_among_good_ones(self) -> None:
        self.assert_prompt(
            "call",
            boto("sts", "GetCallerIdentity")
            + '\nx = await call_boto3("iam", "ListRoles")',
        )

    def test_call_shape_is_reported_before_operation(self) -> None:
        # call と operation が両方外れるときは call
        self.assert_prompt(
            "call",
            boto("lambda", "Invoke") + '\nx = await call_boto3("iam", "ListRoles")',
        )

    def test_reason_names_the_problem(self) -> None:
        verdict = guard.judge(
            'result = await call_boto3(service_name="sts", operation_name="GetCallerIdentity", endpoint_url="http://x")'
        )
        self.assertIn("endpoint_url", verdict.reason)
        verdict = guard.judge(
            "op = 'x'\nresult = await call_boto3(service_name='sts', operation_name=op)"
        )
        self.assertIn("operation_name", verdict.reason)


class TestReachingCallBoto3AnotherWay(JudgeTestCase):
    def test_name_rule(self) -> None:
        self.assert_prompt(
            "name",
            "f = call_boto3",
            src(
                """
                items = [1]
                result = list(map(call_boto3, items))
                """
            ),
            'p = functools.partial(call_boto3, service_name="s3")',
            '[call_boto3][0](service_name="sts", operation_name="GetCallerIdentity")',
            "def f(call_boto3):\n    return call_boto3",
            "call_boto3 = 1",
            "def call_boto3():\n    pass",
            "async def call_boto3(**kw):\n    return 1",
            "g = lambda call_boto3: call_boto3",
            "import json as call_boto3",
            "from datetime import datetime as call_boto3",
            "try:\n    pass\nexcept Exception as call_boto3:\n    pass",
            "for call_boto3 in []:\n    pass",
            "(call_boto3 := 1)",
            "call_boto3 += 1",
            "global call_boto3",
            "del call_boto3",
            "x = [call_boto3]",
            "x = {'k': call_boto3}",
            "print(call_boto3)",
            "await call_boto3",
            "x = call_boto3 if True else 1",
            "x = (call_boto3 or 1)(service_name='sts', operation_name='GetCallerIdentity')",
            "x = (lambda: call_boto3)()(service_name='sts', operation_name='GetCallerIdentity')",
        )

    def test_string_rule(self) -> None:
        self.assert_prompt(
            "string",
            'x = "call_boto3"',
            src(
                """
                y = 1
                x = f"call_boto3 {y}"
                """
            ),
            src(
                """
                y = 1
                x = f"{y} and call_boto3"
                """
            ),
            'x = "a call_boto3 b"',
            "x = ['call_boto3']",
            "x = {'call_boto3': 1}",
            'def f():\n    "call_boto3"',
        )

    def test_attribute_named_call_boto3(self) -> None:
        self.assert_prompt("attribute", "x = {}\ny = x.call_boto3")


class TestReflectionAndEscapes(JudgeTestCase):
    def test_forbidden_names(self) -> None:
        self.assert_prompt(
            "name",
            src(
                """
                x = {}
                y = getattr(x, "y")
                """
            ),
            "x = globals()",
            "x = locals()",
            "x = vars()",
            'x = eval("1")',
            'exec("x=1")',
            'x = compile("1", "", "eval")',
            '__import__("os")',
            "x = __builtins__",
            'x = open("x")',
            "x = input()",
            "x = dir()",
            'x = memoryview(b"")',
            "x = object()",
            "x = super()",
            "x = {}\nsetattr(x, 'a', 1)",
            "x = {}\ndelattr(x, 'a')",
            "breakpoint()",
            "help()",
            "exit()",
            "quit()",
            "x = Ellipsis",
            "x = NotImplemented",
            "x = copyright",
            "x = classmethod",
            "x = staticmethod",
            "x = property",
            "x = aiter",
            "x = anext",
            "x = __debug__",
            "x = __name__",
            "x = __class__",
        )

    def test_exception_classes_are_allowed(self) -> None:
        # 例外クラスは、組み込みの一覧から許している
        self.assert_allowed(
            "x = ValueError('a')",
            "x = KeyError",
            "x = BaseException",
            "x = TimeoutError",
            "x = Warning",
        )

    def test_fake_bindings(self) -> None:
        self.assert_prompt(
            "name",
            "if False:\n    eval = None\nresult = eval('1')",
            "def getattr(a, b):\n    ...",
            "if False:\n    __builtins__ = None\nresult = __builtins__['eval']('1')",
            "f = lambda exec: exec",
            "(eval := 1)",
            "for getattr in []:\n    pass",
            "try:\n    pass\nexcept Exception as eval:\n    pass",
            "import json as getattr",
            "from datetime import datetime as open",
            "import asyncio as eval",
            "global eval",
            "def f(vars):\n    pass",
            "def f(*globals):\n    pass",
            "def f(**compile):\n    pass",
            "def f(a, /, b, *, __import__):\n    pass",
            "with StringIO() as exec:\n    pass",
            "x = [open for open in []]",
            "del eval",
            "async def eval():\n    pass",
        )

    def test_dunder_attributes(self) -> None:
        self.assert_prompt(
            "attribute",
            "(lambda: 0).__globals__",
            "x = {}\ny = x.__dict__",
            "x = {}\ny = x.__class__.__mro__",
            "x = {}\ny = x.__class__.__subclasses__()",
            "e = ValueError()\ny = e.__traceback__",
            "def f():\n    pass\ny = f.__code__",
            "x = {}\ny = x.__init__",
            "x = {}\ny = x.__getattribute__",
            "x = {}\ny = x.__class__.__bases__",
            "x = {}\ny = x.__class__.__init__.__globals__",
            "x = {}\ny = x.__class__.__subclasses__()",
            "x = {}\ny = x.__class__.__name__.__class__",
            "x = {}\ny = x.__reduce__()",
            "x = {}\ny = x.__module__",
            "y = str.__dict__",
            "x = {}\nx.__name__ = 'a'",
            "x = {}\nx.__class__ = dict",
        )

    def test_frame_and_coroutine_internals(self) -> None:
        self.assert_prompt(
            "attribute",
            "c = 1\ny = c.cr_frame.f_globals",
            "g = 1\ny = g.gi_frame",
            "tb = 1\ny = tb.tb_frame.f_back",
            "c = 1\ny = c.cr_await",
            "g = 1\ny = g.gi_code",
            "g = 1\ny = g.ag_frame",
            "f = 1\ny = f.f_builtins",
            "g = 1\ng.send(None)",
            "g = 1\ng.throw(ValueError)",
            "x = asyncio.gather()\ny = x.get_loop()",
            "x = asyncio.gather()\nx.add_done_callback(print)",
            "x = asyncio.gather()\nx.result()",
        )

    def test_module_traversal(self) -> None:
        self.assert_prompt(
            "attribute",
            "x = asyncio.sys.modules",
            'json.codecs.open("x")',
            "x = asyncio.subprocess",
            'asyncio.create_subprocess_exec("ls")',
            "asyncio.get_event_loop()",
            "asyncio.to_thread(print)",
            "typing.get_type_hints(print)",
            "functools.reduce(print, [])",
            "x = collections.abc",
            "x = re.sys",
            "x = uuid.os",
            "x = json.decoder",
            "x = datetime.sys",
            "x = asyncio.run",
            "x = asyncio.create_task",
            "x = asyncio.new_event_loop",
            "x = asyncio.get_running_loop",
            "x = asyncio.events",
            "x = functools.partial",
            "x = functools.partialmethod",
            "x = functools.wraps",
            "x = itertools.starmap",
            "x = csv.writer",
            "x = dataclasses.make_dataclass",
            "x = enum.Enum",
            "x = string.Template",
            "x = typing.cast",
            "x = decimal.Decimal",
            "x = fractions.Fraction",
            "x = statistics.stdev",
            "x = math.pi",
            "x = StringIO().buffer",
            "x = ClientError.__init__",
        )

    def test_attribute_assignment(self) -> None:
        self.assert_prompt(
            "attribute",
            "json.dumps = str",
            "x = {}\ndel x.y",
            "x = {}\nx.a = 1",
            "x = {}\nx.a += 1",
            "x = {}\nx.items = 1",
            "for json.dumps in []:\n    pass",
            "with StringIO() as asyncio.sleep:\n    pass",
            "x = {}\n(x.a, y) = (1, 2)",
        )

    def test_type_only_as_type_of_x_dunder_name(self) -> None:
        # `type(式).__name__` 以外の type は、クラスを作れてしまうので使えない
        self.assert_prompt(
            "name",
            "x = 1\ny = type(x)",
            "x = 1\ny = str(type(x))",
            "t = type",
            "x = 1\ny = isinstance(x, type)",
            'type(type)("X", (), {})',
            'type(*["X", (), {}])',
            'type("X", (), {})',
            "x = y = 1\ny = type(x, y).__name__",
            "type(x=1).__name__",
            "for type in []:\n    pass",
            "def f(type):\n    pass",
            # 上の形に似ていて外れるもの
            "type().__name__",
            "type(1, x=2).__name__",
            "type(1, **{}).__name__",
            "str(type).__name__",
            "print(type).__name__",
            "x = 1\ny = [type][0](x).__name__",
            "type(1, 2)",
            "type(1, **{})",
            "type(1, *[2])",
            "args = [1]\ny = type(*args).__name__",
            'x = type("X", (object,), {})',
            "x = [type('X', (), {})]",
            "x = 1\ny = type(x).__name__.upper\nz = type(x)",
            "x = 1\ny = (type)(x)",
            "x = 1\ny = type(x).__name__\nz = type",
            "x = 1\ny = {}\nz = type(x).__subclasses__()",
            "x = 1\ny = type(type(x)).__name__\nz = type(x)",
            "type = 1",
            "type: int = 1",
            "(type := 1)",
            "import json as type",
            "from datetime import datetime as type",
            "try:\n    pass\nexcept Exception as type:\n    pass",
            "global type",
            "del type",
            "async def type():\n    pass",
            "with StringIO() as type:\n    pass",
            "f = lambda type: type",
            "x = [type for type in []]",
            "def f(*, type=1):\n    pass",
            "def f(**type):\n    pass",
            "x = {}\ny = x.get(type)",
            "x = {type: 1}",
            "print(type)",
            "x = (lambda: type)()(1)",
        )

    def test_type_of_x_dunder_name_is_allowed(self) -> None:
        self.assert_allowed(
            "e = ValueError()\nx = type(e).__name__",
            "e = ValueError()\nx = f'{type(e).__name__}: {e}'",
            "x = type(1).__name__",
            "x = type(type(1).__name__).__name__",
            "x = [type(i).__name__ for i in range(3)]",
            "x = {type(i).__name__: i for i in [1, 'a']}",
            "x = type({'a': 1}['a']).__name__ == 'int'",
        )

    def test_dunder_class_only_as_class_of_x_dunder_name(self) -> None:
        self.assert_allowed(
            "e = ValueError()\nx = e.__class__.__name__",
            "x = 1\ny = f'{x.__class__.__name__}'",
            "x = (1).__class__.__name__",
        )
        self.assert_prompt(
            "attribute",
            "x = 1\ny = x.__class__",
            'x = 1\ny = x.__class__("X", (), {})',
            "x = 1\ny = x.__class__.__class__.__name__",
            "x = 1\ny = x.__class__.__class__",
            "x = 1\ny = x.__class__.upper",
            "x = 1\ny = [x.__class__]",
            "x = 1\ny = x.__class__.__name__.__class__",
            "x = 1\ny = x.__class__()",
            "x = 1\ny = (x.__class__)",
            "x = 1\nz = x.__class__\ny = z.__name__",
            "x = 1\nprint(x.__class__)",
            "x = 1\ny = isinstance(x, x.__class__)",
            "x = 1\nx.__class__ = int",
            "x = 1\ndel x.__class__",
            "x = 1\ny = asyncio.__class__",
            "y = print.__class__",
            "y = ValueError.__class__",
            "y = str.__class__('X', (), {})",
            "x = 1\ny = x.__class__.__name__ = 'a'",
        )

    def test_format_and_format_map_are_not_allowed(self) -> None:
        # 書式文字列の中で属性をたどれるので、属性の許可リストを素通りする
        self.assert_prompt(
            "attribute",
            "def f():\n    pass\nx = '{0.__globals__}'.format(f)",
            'x = {"a": 1}\ny = "{x}".format_map(x)',
            "y = 'a{}'.format(1)",
            "x = {}\ny = '{a}'.format(**x)",
            "y = str.format('a')",
            "y = ''.format",
            "x = 'a'\ny = x.format_map({})",
        )
        # 組み込みの format(値, 書式) と f 文字列は、属性をたどらないので使える
        self.assert_allowed(
            "y = format(1.5, '.1f')",
            "x = 1.5\ny = f'{x:.1f} {x!r} {x.is_integer()}'",
            "x = {'a': 1}\ny = f\"{x['a']}\"",
            "y = '%s-%s' % (1, 2)",
            "y = 'a' + str(1) + ','.join(['b'])",
        )

    def test_math_log_is_not_allowed(self) -> None:
        # `log` を許すと asyncio.log (モジュール) に届く
        self.assert_prompt(
            "attribute", "x = math.log(2)", "x = asyncio.log", "x = math.log10"
        )
        self.assertNotIn("log", guard.SAFE_ATTRS)

    def test_identifiers_are_normalized_before_they_are_checked(self) -> None:
        # Python は識別子を NFKC に正規化する。全角で書いても、ASCII と同じように止める。
        # ソースは \u エスケープで書く (全角文字を直接書かない)
        fw_eval = "\uff45\uff56\uff41\uff4c"  # eval
        fw_getattr = "\uff47\uff45\uff54\uff41\uff54\uff54\uff52"  # getattr
        fw_type = "\uff54\uff59\uff50\uff45"  # type
        fw_call_boto3 = "\uff43\uff41\uff4c\uff4c_\uff42\uff4f\uff54\uff4f\uff13"
        fw_o = "\uff4f"  # o
        self.assert_prompt(
            "name",
            f"{fw_eval}('1')",
            f"x = {{}}\ny = {fw_getattr}(x, 'a')",
            f"{fw_eval} = None",
            f"def {fw_getattr}(a, b):\n    pass",
            f"x = 1\ny = {fw_type}(x)",
            f"{fw_type}('X', (), {{}})",
            f"global {fw_eval}",
            f"try:\n    pass\nexcept Exception as {fw_eval}:\n    pass",
            f"import json as {fw_eval}",
            f"from datetime import datetime as {fw_getattr}",
            f"f = lambda {fw_eval}: 1",
            f"f = {fw_call_boto3}",
            f"{fw_call_boto3} = 1",
            f"def f({fw_call_boto3}):\n    pass",
        )
        self.assert_prompt(
            "attribute",
            f"x = {{}}\ny = x.__gl{fw_o}bals__",
            "x = {}\ny = x.__cl\uff41ss__",
            "x = {}\ny = x.__cl\uff41ss__.__mro__",
            f"def f():\n    pass\ny = f.__c{fw_o}de__",
            "y = asyncio.s\uff59s",
        )
        self.assert_prompt("import", f"import {fw_o}s", "import s\uff59s")
        # 正規化したあとが許可された形なら、全角でも通る
        self.assert_allowed(f"x = 1\ny = {fw_type}(x).__name__")

    def test_full_width_call_boto3_is_the_same_name(self) -> None:
        # 全角で書いた call_boto3 の呼び出しは、ASCII と同じに判定される
        fw = "\uff43\uff41\uff4c\uff4c_\uff42\uff4f\uff54\uff4f\uff13"
        self.assert_allowed(
            f'result = await {fw}(service_name="sts", operation_name="GetCallerIdentity")'
        )
        self.assert_prompt(
            "operation",
            f'result = await {fw}(service_name="sts", operation_name="AssumeRole")',
        )
        self.assert_prompt("call", f'result = await {fw}("sts", "GetCallerIdentity")')
        # キーワード名も正規化される。operation_name と同じ名前になり、表にない "x" で止まる
        self.assert_prompt(
            "operation",
            f'result = await {fw}(service_name="sts", operation_nam\uff45="x")',
        )

    def test_unknown_globals(self) -> None:
        self.assert_prompt(
            "name",
            'aws_mcp.search_functions("x")',
            'boto3.client("s3")',
            "botocore.exceptions",
            "some_undefined_helper()",
            "x = result",
            "x = sys",
            "x = os",
            "x = subprocess",
            "x = urllib",
            "x = base64",
            "x = hashlib",
            "x = datetime_",
            "x = Decimal",
            "x = defaultdict",
            "x = Counter",
            "x = timezone",
            "x = partial",
            "x = Path",
            "x = boto3_session",
            "x = await_",
        )

    def test_name_rule_wins_over_later_rules(self) -> None:
        # name の方が attribute より先に判定される
        self.assert_prompt("name", "x = eval\ny = x.__globals__")


class TestImports(JudgeTestCase):
    def test_disallowed_imports(self) -> None:
        self.assert_prompt(
            "import",
            "import os",
            "import sys",
            "import subprocess",
            "import boto3",
            "import aws_mcp",
            "import zipfile",
            "import asyncio.subprocess",
            "import os.path",
            "from os import path",
            "from asyncio import subprocess",
            "from json import *",
            "from . import x",
            "from functools import partial",
            "from .json import loads",
            "from .. import json",
            "from asyncio import create_subprocess_exec",
            "from asyncio import events",
            "from typing import get_type_hints",
            "from collections import abc",
            "from datetime import sys",
            "import json, os",
            "import json.decoder",
            "import builtins",
            "import importlib",
            "import io",
            "import pathlib",
            "import socket",
            "import urllib.request",
            "import __future__",
            "from __future__ import annotations",
            "import asyncio as a, os as b",
            "from boto3 import client",
            "from botocore.exceptions import ClientError",
        )

    def test_import_before_name(self) -> None:
        # import ルールは name ルールより先
        self.assert_prompt("import", "import os\nx = eval")


class TestNodes(JudgeTestCase):
    def test_class_definition(self) -> None:
        self.assert_prompt(
            "node",
            "class A:\n    pass",
            "class A(Exception):\n    pass",
            "class A(metaclass=type):\n    pass",
            "class A:\n    x = 1\n\n    def f(self):\n        return 1",
            "def f():\n    class A:\n        pass",
        )

    def test_match_statement(self) -> None:
        # Python 3.9 では構文エラー (parse)。どちらでも通さない
        script = "x = 1\nmatch x:\n    case 1:\n        pass\n    case _:\n        pass"
        verdict = guard.judge(script)
        self.assertFalse(verdict.allowed)
        self.assertEqual("node" if PY310 else "parse", verdict.rule)

    @unittest.skipUnless(sys.version_info >= (3, 11), "except* は 3.11 から")
    def test_try_star(self) -> None:
        self.assert_prompt("node", "try:\n    pass\nexcept* ValueError:\n    pass")

    @unittest.skipUnless(sys.version_info >= (3, 12), "型パラメータは 3.12 から")
    def test_type_parameters(self) -> None:
        self.assert_prompt("node", "type X = int", "def f[T](x):\n    return x")

    @unittest.skipUnless(sys.version_info >= (3, 14), "t-string は 3.14 から")
    def test_template_string(self) -> None:
        self.assert_prompt("node", 'x = 1\ny = t"{x}"')

    def test_node_reason_names_the_type(self) -> None:
        verdict = guard.judge("class A:\n    pass")
        self.assertIn("ClassDef", verdict.reason)

    def test_node_rule_wins_over_import_and_name(self) -> None:
        self.assert_prompt("node", "import os\nclass A:\n    pass\nx = eval")

    def test_all_ast_nodes_are_known_or_rejected(self) -> None:
        # 許可リストの名前が、実在しないクラス名の打ち間違いになっていないか
        existing = {name for name in dir(ast) if isinstance(getattr(ast, name), type)}
        self.assertEqual(set(), set(guard.ALLOWED_NODE_NAMES) - existing)


class TestInput(JudgeTestCase):
    def test_syntax_errors(self) -> None:
        self.assert_prompt(
            "parse",
            "def (",
            "x =",
            "x = (",
            "return 1 +",
            "x = 1\x00",
            "if True:\nx = 1",
            "x = $",
            "\ufeff\x00",
        )

    def test_too_long(self) -> None:
        verdict = guard.judge("#" * (guard.MAX_CODE_LENGTH + 1))
        self.assertEqual((False, "size"), (verdict.allowed, verdict.rule))
        self.assertIn("50000", verdict.reason)
        self.assert_prompt("size", "x = 1\n" * 10_000)

    def test_deeply_nested(self) -> None:
        # 括弧の入れ子は、どのバージョンでも構文エラーになる
        self.assert_prompt(
            "parse",
            "x = " + "(" * 5000 + ")" * 5000,
            "x = " + "[" * 5000 + "]" * 5000,
            "x = " + "f(" * 5000 + ")" * 5000,
        )

    def test_deep_trees_never_raise(self) -> None:
        # 深い木は、バージョンによって構文エラーになったり通ったりする。例外にならないことだけを確かめる
        for code in (
            "x = " + "-" * 20_000 + "1",
            "x = 1" + " + 1" * 20_000,
            "x = " + "[" * 150 + "]" * 150,
            "x = 1\n" + "if x:\n" + " " * 1 + "pass\n",
        ):
            with self.subTest(code=code[:30]):
                self.assertIsInstance(guard.judge(code), guard.Verdict)

    def test_moderately_nested_is_fine(self) -> None:
        self.assert_allowed("x = " + "[" * 50 + "]" * 50)

    def test_size_is_checked_before_parse(self) -> None:
        verdict = guard.judge("(" * (guard.MAX_CODE_LENGTH + 1))
        self.assertEqual("size", verdict.rule)

    def test_parse_is_checked_before_node(self) -> None:
        self.assert_prompt("parse", "class A:\n    pass\ndef (")

    def test_non_ascii_script(self) -> None:
        self.assert_allowed("名前 = 'あ'\nresult = 名前")


class TestVerdict(unittest.TestCase):
    def test_shape(self) -> None:
        verdict = guard.judge("x = 1")
        self.assertIsInstance(verdict, tuple)
        allowed, rule, reason = verdict
        self.assertEqual((True, "ok"), (allowed, rule))
        self.assertIsInstance(reason, str)

    def test_rule_labels(self) -> None:
        labels = {rule for rule, _ in guard.CHECKS} | {"size", "parse"}
        self.assertEqual(
            {
                "size",
                "parse",
                "node",
                "import",
                "name",
                "attribute",
                "string",
                "call",
                "operation",
            },
            labels,
        )
        order = [rule for rule, _ in guard.CHECKS]
        self.assertEqual(
            ["node", "import", "name", "attribute", "string", "call", "operation"],
            order,
        )


class TestSafeLists(unittest.TestCase):
    """許可リストに、モジュールや内部に届く名前が混ざっていないことを固定する。"""

    def test_safe_attrs_exclude_dangerous_names(self) -> None:
        dangerous = {
            "sys",
            "os",
            "modules",
            "subprocess",
            "events",
            "codecs",
            "abc",
            "types",
            "partial",
            "reduce",
            "get_type_hints",
            "attrgetter",
            "mro",
            "cr_frame",
            "gi_frame",
            "f_globals",
            "tb_frame",
            "get_loop",
            "__dict__",
            "__globals__",
            "__code__",
            "__mro__",
            "__subclasses__",
            "__traceback__",
            "__bases__",
            "__builtins__",
            "__import__",
            "open",
            "system",
            "run",
            "to_thread",
            "get_event_loop",
            "create_subprocess_exec",
            # 書式文字列の中で属性をたどる / asyncio.log に届く
            "format",
            "format_map",
            "log",
        }
        self.assertEqual(set(), dangerous & guard.SAFE_ATTRS)

    def test_safe_attrs_contain_the_extras_from_the_spec(self) -> None:
        for name in (
            "gather",
            "sleep",
            "Semaphore",
            "wait_for",
            "loads",
            "dumps",
            "JSONDecodeError",
            "UTC",
            "compile",
            "escape",
            "monotonic",
            "perf_counter",
            "from_iterable",
            "zip_longest",
            "response",
            "args",
            "__name__",
            "__class__",
            "get",
            "items",
            "isoformat",
            "findall",
        ):
            with self.subTest(name=name):
                self.assertIn(name, guard.SAFE_ATTRS)

    def test_dangerous_builtins_are_forbidden(self) -> None:
        for name in (
            "getattr",
            "setattr",
            "delattr",
            "globals",
            "locals",
            "vars",
            "eval",
            "exec",
            "compile",
            "__import__",
            "open",
            "input",
            "dir",
            "memoryview",
            "object",
            "super",
            "breakpoint",
            "classmethod",
            "staticmethod",
            "property",
            "aws_mcp",
            "boto3",
            "botocore",
        ):
            with self.subTest(name=name):
                self.assertIn(name, guard.FORBIDDEN_NAMES)
                self.assertNotIn(name, guard.SAFE_BUILTINS)

    def test_safe_builtins_and_forbidden_names_do_not_overlap(self) -> None:
        self.assertEqual(set(), guard.SAFE_BUILTINS & guard.FORBIDDEN_NAMES)

    def test_exception_classes_are_safe_builtins(self) -> None:
        for name in ("Exception", "BaseException", "ValueError", "KeyError"):
            with self.subTest(name=name):
                self.assertIn(name, guard.SAFE_BUILTINS)

    def test_allowed_modules_are_the_sandbox_modules(self) -> None:
        self.assertEqual(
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
            },
            set(guard.ALLOWED_MODULES),
        )

    def test_read_only_table_is_the_spec_table(self) -> None:
        self.assertEqual(
            {
                "sts": ("GetCallerIdentity",),
                "cloudformation": ("Describe*", "List*", "GetTemplate*"),
                "logs": ("Describe*", "FilterLogEvents"),
                "cloudwatch": ("DescribeAlarms", "GetMetric*", "ListMetrics"),
                "ssm": (
                    "DescribeInstanceInformation",
                    "ListCommands",
                    "ListCommandInvocations",
                ),
                "iam": (
                    "List*",
                    "GetRole",
                    "GetRolePolicy",
                    "GetPolicy",
                    "GetPolicyVersion",
                ),
                "lambda": (
                    "ListLayers",
                    "ListLayerVersions",
                    "GetLayerVersion",
                    "GetAccountSettings",
                ),
                "cloudtrail": ("LookupEvents",),
                "s3": ("HeadObject", "GetBucketLocation"),
                "stepfunctions": ("ListStateMachines", "ListExecutions"),
            },
            guard.READ_ONLY_OPERATIONS,
        )

    def test_guard_imports_only_the_standard_library_it_needs(self) -> None:
        # サブプロセス・ネットワーク・ファイル読み込みに届くモジュールを足さない
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                modules.add(node.module or "")
        self.assertEqual(
            {
                "__future__",
                "ast",
                "builtins",
                "collections",
                "datetime",
                "io",
                "json",
                "re",
                "sys",
                "typing",
            },
            modules,
        )


class TestReachability(unittest.TestCase):
    """許可リストの名前だけでたどれるオブジェクトを、実際のモジュールから洗い出す。

    SAFE_ATTRS に名前を足したとき、危険なモジュールや組み込み関数に届く道ができたら、
    ここで落ちる。何も呼ばず、属性を読むだけ。
    """

    MAX_VISITED = 20_000

    # 組み込みのうち、届いてはいけないもの (オブジェクトの同一性で比べる)
    FORBIDDEN_BUILTINS = (
        "eval",
        "exec",
        "compile",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "open",
        "__import__",
        "input",
        "breakpoint",
    )
    # 届いてはいけないモジュール
    FORBIDDEN_MODULES = frozenset(
        {
            "sys",
            "os",
            "builtins",
            "importlib",
            "subprocess",
            "io",
            "types",
            "inspect",
            "operator",
            "posix",
            "nt",
            "socket",
            "ctypes",
            "pickle",
            "marshal",
            "shutil",
            "pathlib",
            "logging",
            "threading",
            "multiprocessing",
            "concurrent",
            "codecs",
            "abc",
        }
    )
    # 届いてよいモジュール。許可しているモジュール自身と、名前の衝突で届く次の 2 つ
    # (Python 3.9 と 3.15 で洗い出した結果は同じ。増えたら理由を確かめてからここに足す)
    #   copy          `dataclasses.copy` (名前 `copy` は dict.copy から許可リストに入っている)。
    #                 名前でたどれるのは copy.copy だけで、浅いコピーを返す。新しい力は無い
    #   json.scanner  `json.scanner` (名前 `scanner` は re.Pattern.scanner から)。たどれるのは
    #                 re (許可済み) と例外クラスだけ
    # time (`uuid.time`)、re (`Match.re`)、functools などは、許可しているモジュール自身
    EXPECTED_MODULES = frozenset(guard.ALLOWED_MODULES) | {"copy", "json.scanner"}

    @staticmethod
    def roots() -> list[object]:
        roots: list[object] = [
            importlib.import_module(name) for name in sorted(guard.ALLOWED_MODULES)
        ]
        roots += [
            getattr(builtins, name)
            for name in sorted(guard.SAFE_BUILTINS)
            if hasattr(builtins, name)
        ]
        roots += [io.StringIO, io.BytesIO, *guard._DATA_TYPES]
        try:
            from botocore.exceptions import ClientError
        except (
            ImportError
        ):  # サンドボックスには ClientError があるが、ここには無いこともある
            pass
        else:
            roots.append(ClientError)
        return roots

    @staticmethod
    def default_names() -> frozenset[str]:
        # `__class__` は `式.__class__.__name__` の形でしか使えない (文字列になるだけ) ので、
        # たどらない。たどると、どのクラスからも `type` に届いてしまう
        return guard.SAFE_ATTRS - {"__class__"}

    def walk(
        self, names: frozenset[str] | None = None
    ) -> tuple[set[str], list[str], int]:
        """(届いたモジュール名, 届いてはいけない組み込み, 訪れた数)。何も呼ばない。"""
        names = self.default_names() if names is None else names
        forbidden = {
            id(getattr(builtins, name)): name
            for name in self.FORBIDDEN_BUILTINS
            if hasattr(builtins, name)
        }
        missing = object()
        seen: dict[int, object] = {}  # 参照を持って、id が使い回されないようにする
        queue = collections.deque(self.roots())
        modules: set[str] = set()
        hits: list[str] = []
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            while queue:
                obj = queue.popleft()
                if id(obj) in seen:
                    continue
                seen[id(obj)] = obj
                self.assertLess(len(seen), self.MAX_VISITED, "たどる数の上限に達した")
                if isinstance(obj, types.ModuleType):
                    modules.add(obj.__name__)
                for name in sorted(names):
                    try:
                        child = getattr(obj, name)
                    except Exception:  # 読めない属性は、たどれないだけ
                        child = missing
                    if child is missing:
                        continue
                    if id(child) in forbidden:
                        hits.append(f"{forbidden[id(child)]} (.{name})")
                    if child is type:
                        hits.append(f"type (.{name})")
                    # モジュール・クラス・関数はたどる。データの値は、その型 (クラス) の属性が
                    # 同じものを返すので、型に置き換える
                    keep = isinstance(child, (types.ModuleType, type)) or callable(
                        child
                    )
                    queue.append(child if keep else type(child))
        return modules, hits, len(seen)

    def test_allowed_names_reach_no_dangerous_module_or_builtin(self) -> None:
        started = time.perf_counter()
        modules, hits, visited = self.walk()
        elapsed = time.perf_counter() - started
        self.assertEqual([], hits)
        self.assertEqual(set(), modules & self.FORBIDDEN_MODULES)
        self.assertEqual(set(), modules - self.EXPECTED_MODULES)
        # 空振りでないこと: 根のモジュールは全部たどっていて、たどった数も十分ある
        self.assertLessEqual(set(guard.ALLOWED_MODULES), modules)
        self.assertGreater(visited, 100)
        self.assertLess(elapsed, 2.0)

    def test_expected_modules_do_not_include_dangerous_ones(self) -> None:
        self.assertEqual(set(), self.EXPECTED_MODULES & self.FORBIDDEN_MODULES)

    def test_walk_notices_a_name_that_opens_a_path(self) -> None:
        # 対照実験。危ない名前を足すと、同じ洗い出しで引っかかること
        base = self.default_names()
        modules, _, _ = self.walk(base | {"log"})
        self.assertIn("asyncio.log", modules - self.EXPECTED_MODULES)
        modules, _, _ = self.walk(base | {"subprocess"})
        self.assertIn("asyncio.subprocess", modules - self.EXPECTED_MODULES)
        _, hits, _ = self.walk(base | {"__class__"})
        self.assertTrue(any(hit.startswith("type ") for hit in hits), hits)

    def test_walk_stops_at_the_cap(self) -> None:
        with (
            mock.patch.object(self, "MAX_VISITED", 50),
            self.assertRaises(AssertionError),
        ):
            self.walk()


class HookTestCase(unittest.TestCase):
    def run_main(self, stdin: str, argv: list[str] | None = None) -> tuple[int, str]:
        with (
            mock.patch("sys.stdin", io.StringIO(stdin)),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            code = guard.main([] if argv is None else argv)
        return code, out.getvalue()

    def run_process(
        self, stdin: str | bytes, *args: str
    ) -> subprocess.CompletedProcess[str]:
        data = stdin.encode() if isinstance(stdin, str) else stdin
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            input=data,
            capture_output=True,
            check=False,
        )
        return subprocess.CompletedProcess(
            proc.args,
            proc.returncode,
            proc.stdout.decode("utf-8"),
            proc.stderr.decode("utf-8"),
        )

    @staticmethod
    def payload(
        code: object,
        event: object = "PreToolUse",
        tool: object = "mcp__aws-mcp__aws___run_script",
    ) -> dict:
        return {
            "hook_event_name": event,
            "tool_name": tool,
            "tool_input": {"code": code},
        }


ALLOWED_SCRIPT = boto("sts", "GetCallerIdentity")
WRITE_SCRIPT = boto("cloudformation", "DeleteStack")
PERMISSION_ALLOW = {
    "hookSpecificOutput": {
        "hookEventName": "PermissionRequest",
        "decision": {"behavior": "allow"},
    }
}


class TestHookOutput(HookTestCase):
    def test_pre_tool_use_allow(self) -> None:
        code, stdout = self.run_main(json.dumps(self.payload(ALLOWED_SCRIPT)))
        self.assertEqual(0, code)
        output = json.loads(stdout)["hookSpecificOutput"]
        self.assertEqual("PreToolUse", output["hookEventName"])
        self.assertEqual("allow", output["permissionDecision"])
        self.assertTrue(output["permissionDecisionReason"])
        self.assertEqual(
            {"hookEventName", "permissionDecision", "permissionDecisionReason"},
            set(output),
        )

    def test_pre_tool_use_reason_is_not_escaped(self) -> None:
        # ensure_ascii=False
        _, stdout = self.run_main(json.dumps(self.payload(ALLOWED_SCRIPT)))
        self.assertIn("参照系の API だけを呼ぶスクリプトです", stdout)
        self.assertNotIn("\\u", stdout)

    def test_permission_request_allow_is_exact(self) -> None:
        code, stdout = self.run_main(
            json.dumps(self.payload(ALLOWED_SCRIPT, event="PermissionRequest"))
        )
        self.assertEqual(0, code)
        self.assertEqual(PERMISSION_ALLOW, json.loads(stdout))
        self.assertEqual(1, len(stdout.strip().splitlines()))

    def test_write_script_prints_nothing(self) -> None:
        for event in ("PreToolUse", "PermissionRequest"):
            with self.subTest(event=event):
                code, stdout = self.run_main(
                    json.dumps(self.payload(WRITE_SCRIPT, event=event))
                )
                self.assertEqual((0, ""), (code, stdout))

    def test_other_events_print_nothing(self) -> None:
        for event in (
            "PostToolUse",
            "SessionStart",
            "Stop",
            "",
            None,
            1,
            ["PreToolUse"],
        ):
            with self.subTest(event=event):
                code, stdout = self.run_main(
                    json.dumps(self.payload(ALLOWED_SCRIPT, event=event))
                )
                self.assertEqual((0, ""), (code, stdout))

    def test_missing_event_prints_nothing(self) -> None:
        payload = self.payload(ALLOWED_SCRIPT)
        del payload["hook_event_name"]
        self.assertEqual((0, ""), self.run_main(json.dumps(payload)))

    def test_judged_tool_names(self) -> None:
        for tool in (
            "mcp__aws-mcp__aws___run_script",
            "mcp__other_name__aws___run_script",
            "aws___run_script",
        ):
            for event in ("PreToolUse", "PermissionRequest"):
                with self.subTest(tool=tool, event=event):
                    _, stdout = self.run_main(
                        json.dumps(self.payload(ALLOWED_SCRIPT, event, tool))
                    )
                    self.assertIn('"allow"', stdout)

    def test_other_tool_names_print_nothing(self) -> None:
        for tool in (
            "Bash",
            "mcp__aws-mcp__aws___search_documentation",
            "mcp__aws-mcp__aws___run_script_extra",
            "mcp__aws-mcp__aws___run_scrip",
            "aws___run_script ",
            "",
            None,
            1,
            ["aws___run_script"],
        ):
            with self.subTest(tool=tool):
                code, stdout = self.run_main(
                    json.dumps(self.payload(ALLOWED_SCRIPT, tool=tool))
                )
                self.assertEqual((0, ""), (code, stdout))

    def test_missing_tool_name_prints_nothing(self) -> None:
        payload = self.payload(ALLOWED_SCRIPT)
        del payload["tool_name"]
        self.assertEqual((0, ""), self.run_main(json.dumps(payload)))

    def test_wrong_shapes_print_nothing(self) -> None:
        run_script = "mcp__aws-mcp__aws___run_script"
        raws = [
            "",
            "{",
            "not json",
            "[]",
            "[1, 2]",
            '"x"',
            "1",
            "null",
            "true",
            "{}",
            json.dumps({"tool_name": run_script, "hook_event_name": "PreToolUse"}),
            json.dumps(
                {
                    "tool_name": run_script,
                    "hook_event_name": "PreToolUse",
                    "tool_input": "x",
                }
            ),
            json.dumps(
                {
                    "tool_name": run_script,
                    "hook_event_name": "PreToolUse",
                    "tool_input": ["code"],
                }
            ),
            json.dumps(
                {
                    "tool_name": run_script,
                    "hook_event_name": "PreToolUse",
                    "tool_input": None,
                }
            ),
            json.dumps(self.payload(1)),
            json.dumps(self.payload(None)),
            json.dumps(self.payload([ALLOWED_SCRIPT])),
            json.dumps(self.payload({"a": 1})),
            json.dumps(
                {
                    "tool_name": run_script,
                    "hook_event_name": "PreToolUse",
                    "tool_input": {},
                }
            ),
        ]
        for raw in raws:
            with self.subTest(raw=raw):
                self.assertEqual((0, ""), self.run_main(raw))
                proc = self.run_process(raw)
                self.assertEqual((0, ""), (proc.returncode, proc.stdout))

    def test_non_utf8_stdin_prints_nothing(self) -> None:
        proc = self.run_process(b"\xff\xfe{")
        self.assertEqual((0, ""), (proc.returncode, proc.stdout))

    def test_extra_payload_fields_are_ignored(self) -> None:
        payload = self.payload(ALLOWED_SCRIPT, event="PermissionRequest")
        payload.update(session_id="s", cwd="/", extra={"a": 1})
        _, stdout = self.run_main(json.dumps(payload))
        self.assertEqual(PERMISSION_ALLOW, json.loads(stdout))

    def test_tool_input_with_another_key_prints_nothing(self) -> None:
        # ツールの引数が増えると、実行される内容が変わりうる。code だけのときだけ判定する
        for event in ("PreToolUse", "PermissionRequest"):
            for extra in (
                {"extra": 1},
                {"description": "x"},
                {"timeout": 10},
                {"extra": None},
                {"a": 1, "b": 2},
                {"Code": "x = 1"},
            ):
                with self.subTest(event=event, extra=extra):
                    payload = self.payload(ALLOWED_SCRIPT, event=event)
                    payload["tool_input"].update(extra)
                    self.assertEqual((0, ""), self.run_main(json.dumps(payload)))
                    proc = self.run_process(json.dumps(payload))
                    self.assertEqual(
                        (0, "", ""), (proc.returncode, proc.stdout, proc.stderr)
                    )

    def test_tool_input_with_only_code_is_judged(self) -> None:
        for event in ("PreToolUse", "PermissionRequest"):
            with self.subTest(event=event):
                payload = self.payload(ALLOWED_SCRIPT, event=event)
                self.assertEqual(["code"], list(payload["tool_input"]))
                _, stdout = self.run_main(json.dumps(payload))
                self.assertIn('"allow"', stdout)

    def test_internal_errors_print_nothing_and_exit_0(self) -> None:
        raw = json.dumps(self.payload(ALLOWED_SCRIPT))
        for error in (RuntimeError("x"), RecursionError(), MemoryError(), ValueError()):
            with (
                self.subTest(error=type(error).__name__),
                mock.patch.object(guard, "judge", side_effect=error),
            ):
                self.assertEqual((0, ""), self.run_main(raw))

    def test_internal_error_in_a_check_prints_nothing(self) -> None:
        raw = json.dumps(self.payload(ALLOWED_SCRIPT))
        broken = (("name", mock.Mock(side_effect=RuntimeError("x"))),)
        with mock.patch.object(guard, "CHECKS", broken):
            self.assertEqual((0, ""), self.run_main(raw))

    def test_stdout_failure_exits_0(self) -> None:
        class Broken(io.StringIO):
            def write(self, s: str) -> int:
                raise OSError("closed")

        raw = json.dumps(self.payload(ALLOWED_SCRIPT))
        with (
            mock.patch("sys.stdin", io.StringIO(raw)),
            mock.patch("sys.stdout", Broken()),
        ):
            self.assertEqual(0, guard.main([]))

    def test_real_process_pre_tool_use(self) -> None:
        proc = self.run_process(json.dumps(self.payload(ALLOWED_SCRIPT)))
        self.assertEqual(0, proc.returncode)
        output = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertEqual("allow", output["permissionDecision"])
        self.assertEqual("", proc.stderr)

    def test_real_process_permission_request(self) -> None:
        proc = self.run_process(
            json.dumps(self.payload(ALLOWED_SCRIPT, event="PermissionRequest"))
        )
        self.assertEqual(0, proc.returncode)
        self.assertEqual(PERMISSION_ALLOW, json.loads(proc.stdout))

    def test_real_process_write_script(self) -> None:
        for event in ("PreToolUse", "PermissionRequest"):
            with self.subTest(event=event):
                proc = self.run_process(
                    json.dumps(self.payload(WRITE_SCRIPT, event=event))
                )
                self.assertEqual(
                    (0, "", ""), (proc.returncode, proc.stdout, proc.stderr)
                )

    def test_real_process_deeply_nested_code_prints_nothing(self) -> None:
        code = "x = " + "(" * 5000 + ")" * 5000
        proc = self.run_process(json.dumps(self.payload(code)))
        self.assertEqual((0, "", ""), (proc.returncode, proc.stdout, proc.stderr))


class TestExplain(HookTestCase):
    def test_allow_line(self) -> None:
        proc = self.run_process(ALLOWED_SCRIPT, "--explain")
        self.assertEqual(0, proc.returncode)
        self.assertTrue(proc.stdout.startswith("allow: "), proc.stdout)
        self.assertIn("sts:GetCallerIdentity", proc.stdout)
        self.assertEqual(1, len(proc.stdout.splitlines()))

    def test_prompt_line(self) -> None:
        proc = self.run_process(WRITE_SCRIPT, "--explain")
        self.assertEqual(0, proc.returncode)
        self.assertTrue(proc.stdout.startswith("prompt: [operation] "), proc.stdout)
        self.assertIn("cloudformation:DeleteStack", proc.stdout)
        self.assertEqual(1, len(proc.stdout.splitlines()))

    def test_every_rule_label_is_printed(self) -> None:
        cases = {
            "size": "#" * 50_001,
            "parse": "def (",
            "node": "class A:\n    pass",
            "import": "import os",
            "name": "x = eval",
            "attribute": "x = {}\ny = x.__dict__",
            "string": "x = 'call_boto3'",
            "call": 'await call_boto3("sts", "GetCallerIdentity")',
            "operation": WRITE_SCRIPT,
        }
        for rule, script in cases.items():
            with self.subTest(rule=rule):
                code, stdout = self.run_main(script, ["--explain"])
                self.assertEqual(0, code)
                self.assertTrue(stdout.startswith(f"prompt: [{rule}] "), stdout)

    def test_empty_input_and_garbage_exit_0(self) -> None:
        for raw in ("", "{", "\x00"):
            with self.subTest(raw=raw):
                code, stdout = self.run_main(raw, ["--explain"])
                self.assertEqual(0, code)
                self.assertEqual(1, len(stdout.splitlines()), stdout)

    def test_explain_internal_error_exits_0(self) -> None:
        with mock.patch.object(guard, "judge", side_effect=RuntimeError("x")):
            code, stdout = self.run_main("x = 1", ["--explain"])
        self.assertEqual(0, code)
        self.assertTrue(stdout.startswith("prompt: [internal] "), stdout)

    def test_explain_does_not_read_hook_json(self) -> None:
        # --explain の入力は生のスクリプト。フック用の JSON を渡しても許可にならない
        raw = json.dumps(self.payload(ALLOWED_SCRIPT))
        _, stdout = self.run_main(raw, ["--explain"])
        self.assertTrue(stdout.startswith("prompt: "), stdout)


if __name__ == "__main__":
    unittest.main()
