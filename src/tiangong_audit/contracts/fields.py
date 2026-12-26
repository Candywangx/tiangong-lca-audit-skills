"""Expand the C06 field catalogue against the unprojected, versioned input.

A cue routes a question to the reviewer. It is never itself a disposition.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from decimal import Decimal, DecimalException, InvalidOperation
import hashlib
import json
import re
from typing import Any, Iterator

from .classification import classification_lookup
from .rule_catalog import load_rule_catalog

FIELD_RULE = "common.fields.content"
FLOW_RULE = "common.flow.reuse"
ROOTS = {
    "process": ("processDataSet", "processInformation"),
    "model": ("lifeCycleModelDataSet", "lifeCycleModelInformation"),
    "flow": ("flowDataSet", "flowInformation"),
    "source": ("sourceDataSet", "sourceInformation"),
    "contact": ("contactDataSet", "contactInformation"),
    "flowproperty": ("flowPropertyDataSet", "flowPropertiesInformation"),
    "unitgroup": ("unitGroupDataSet", "unitGroupInformation"),
}
_MISSING = object()


def digest(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def items(value: Any) -> list:
    return value if isinstance(value, list) else ([] if value is None or value is _MISSING else [value])


def scalar(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return str(value).strip()


def texts(value: Any) -> list[str]:
    """Ignore language/namespace metadata. Never count a language tag as content."""
    if isinstance(value, dict):
        return [text for key, v in value.items()
                if key in {"#text", "text", "value"} or re.fullmatch(r"[a-z]{2}(-[A-Za-z]+)?", key)
                for text in texts(v)]
    if isinstance(value, list):
        return [text for v in value for text in texts(v)]
    return [scalar(value)] if scalar(value) else []


def number(value: Any) -> Decimal | None:
    try:
        result = Decimal(scalar(value))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def unpack(raw: dict) -> tuple[str, dict]:
    for candidate in (raw, raw.get("json_ordered"), raw.get("json_tg"), raw.get("json")):
        matches = [(k, candidate[key]) for k, (key, _) in ROOTS.items()
                   if isinstance(as_dict(candidate).get(key), dict)]
        if len(matches) > 1:
            raise ValueError("Multiple dataset roots. Select one versioned object for field review.")
        if matches:
            return matches[0]
    raise ValueError("Field review needs the raw dataset. A projection cannot prove a field is missing.")


def _key(obj: dict, key: str) -> str:
    if key in obj:
        return key
    if (key == "deviationsFromDataTreatmentAndExtrapolationsPrinciples"
            and "deviationsFromTreatmentAndExtrapolationPrinciples" in obj):
        return "deviationsFromTreatmentAndExtrapolationPrinciples"
    alias = key.removeprefix("common:").removeprefix("@")
    return alias if alias in obj else key


def walk(value: Any, segments: list[str], path: str, parent: dict) -> Iterator[tuple]:
    """Keep original array positions and the closest existing evidence pointer."""
    if not segments:
        yield path, value, parent, path
        return
    step, *rest = segments
    key = _key(as_dict(value), step.removesuffix("[]"))
    child = as_dict(value).get(key, _MISSING)
    target = f"{path}/{key}"
    if child is _MISSING or (rest and child is None) or (step.endswith("[]") and child == []):
        suffix = "".join("/" + token.removesuffix("[]") for token in rest)
        yield target + suffix, child, as_dict(value), path if child is _MISSING else target
    elif step.endswith("[]") and isinstance(child, list):
        for i, row in enumerate(child):
            yield from walk(row, rest, f"{target}/{i}", as_dict(value))
    else:
        yield from walk(child, rest, target, as_dict(value))


def _placeholder(text: str, shape: str) -> bool:
    if re.fullmatch(r"[-‐‑–—－…\s/／?？_]+|n/?a|none|null|nan|不适用|无|待填|待定|暂无", text, re.I):
        return True
    return shape in {"base", "route", "mix", "quantitative", "annual", "text"} and bool(re.fullmatch(
        r"未指定|未说明|不详|未知|不知道|不清楚|待补充|无资料|未提供|unspecified|not (?:known|specified|reported|available)"
        r"|unknown|i do(?:n['’]t| not) know", text, re.I))


def _state(value: Any, shape: str) -> str:
    if value is _MISSING:
        return "absent"
    if value is None:
        return "null"
    if value == [] or value == {} or (isinstance(value, str) and not value.strip()):
        return "empty"
    if shape in {"ref", "classification", "allocation"} or isinstance(value, bool):
        return "present"
    values = texts(value)
    if not values:
        return "empty"
    if all(_placeholder(x, shape) for x in values):
        return "placeholder"
    return "present"


def _classification_values(value: Any) -> list:
    result = []
    for group, leaf, code in (("classification", "class", "@classId"),
                              ("elementaryFlowCategorization", "category", "@catId")):
        for node in items(as_dict(value).get(_key(as_dict(value), "common:" + group))):
            for row in items(as_dict(node).get(_key(as_dict(node), "common:" + leaf))):
                result.append(scalar(as_dict(row).get(_key(as_dict(row), code))))
    return result


_AMOUNT = (
    r"[+-]?(?:\d+(?:,\d{3})*(?:[.,]\d+)?|\.\d+)\s*"
    r"(?:千克|公斤|吨公里|吨|件|平方米|立方米|千瓦时|兆焦|"
    r"(?:(?:kg|t)\s*[*·⋅]\s*km|kg|km|m[²³23]|kwh|mj|[tgl])(?![a-z]))"
)
_QUANTITY = re.compile(
    rf"(?:^(?:每|生产|基于|运输|per\s+)?|交付|出厂|出站|厂界|厂门|工厂|出口|出铁口)\s*{_AMOUNT}", re.I
)
_REFERENCE_AMOUNT = re.compile(rf"(?:^|[（(,，；;]\s*)(?:折合|产出|生产|基于|每|per\s+)?\s*{_AMOUNT}", re.I)
_PERFORMANCE = re.compile(r"[/／%％]|含量|强度|热值|纯度|密度|水分|含水率|浓度|效率|比表面积|\bper\b", re.I)


def _quantity_in_spec(text: str) -> bool:
    match = _QUANTITY.search(text)
    if not match:
        return False
    # A grade later in the same field must not hide a separate reference amount.
    tail = text[match.end():].lstrip()
    if re.match(r"(?:[/／·⋅*]|per\b|每|[-–—~～至]|⁻¹)", tail, re.I):
        return False
    return not _PERFORMANCE.search(text) or bool(
        re.match(r"(?:\d+\s*(?:系|N(?=[^A-Za-z]|$))|[A-Za-z一-鿿])", tail)
        and not re.match(r"(?:含量|强度|热值|纯度|密度|水分|含水率|浓度|效率|比表面积)", tail)
    )


def _cues(shape: str, value: Any, parent: dict, kind: str) -> list[str]:
    fields = texts(value)
    notes = []
    if isinstance(value, bool) and shape != "boolean":
        return ["布尔值不能替代本栏应填内容"]
    by_lang = {as_dict(v).get("@xml:lang"): scalar(as_dict(v).get("#text")) for v in items(value)}
    zh = by_lang.get("zh") or scalar(as_dict(value).get("zh"))
    en = by_lang.get("en") or scalar(as_dict(value).get("en"))
    if zh and en and _placeholder(zh, shape) != _placeholder(en, shape):
        notes.append("一个语言栏只有占位表述，核对另一栏的实值和适用语言要求")
    if shape in {"base", "text"} and any(re.search(
            r"^测试数据$|^test data$|请勿发布|"
            r"^(?:验收测试|acceptance test)(?:$|[，,。!！:：]|\s+\d)|"
            r"(?:仅供|仅用于)(?:平台|软件|系统)?验收测试|"
            r"\b(?:software|acceptance) test(?:ing)? only\b|"
            r"(?:^|[.!。！:：;；\n–—-])\s*(?:please\s+)?do not publish\b", s, re.I
    ) for s in fields):
        notes.append("含测试或限制发布说明，请由审核方先核实任务用途")
    if (re.search("[一-鿿]", en) and re.search("[a-zA-Z]", zh)
            and not re.search("[一-鿿]", zh)):
        notes.append("中英文内容可能填反，请分别核对语言标签及原值")
    if shape == "ref":
        for i, row in enumerate(items(value)):
            ref = as_dict(row)
            if not all(scalar(ref.get(_key(ref, key))) for key in ("@refObjectId", "@version")):
                notes.append(f"第{i+1}项缺引用标识或版本")
    elif shape == "classification":
        codes = _classification_values(value)
        if not codes or not all(codes):
            notes.append("未定位到完整分类代码，核对分类体系和层级")
    elif shape == "base":
        if any(_REFERENCE_AMOUNT.search(s) or re.search(
            r"年产(?:量|\s*[\d零〇一二三四五六七八九十百千万亿两])|从摇篮到|从大门到|功能单位|"
            r"(?:19|20)\d{2}年|cradle.to.|gate.to.gate|"
            r"生命周期模型|life cycle model|(?:^|\s)\d+\s*(?:千瓦|kW)\s*电堆", s, re.I
        ) for s in fields):
            notes.append("基础名称可能混入计量基准、产量、年期或系统边界")
        if any(re.search(r"[;；]|生产混合|消费混合|单一过程|用于.{2,}生产|待补|待核|修订版|个人版|草稿版", s) for s in fields):
            notes.append("核对是否拼入整段名称、工艺、交付信息或临时备注")
        if any(re.search(r"\d\s*[%％]|(?:纯度|热值|含量|浓度)\s*\d", s) for s in fields):
            notes.append("区分必要的行业名称限定与应另列的定量属性")
        if kind == "flow" and any(re.search(r"用电量?|耗电量?|[（(][^）)]*生产(?:工序|过程)?[）)]", s) for s in fields):
            notes.append("核对是否以工序用途代替流本身的通用名称")
    elif shape in {"route", "mix"}:
        names = {s.casefold() for s in texts(parent.get("baseName"))}
        if any(s.casefold() in names for s in fields):
            notes.append("该栏重复基础名称，核实有无提供对应信息")
        if shape == "route" and any(re.match(r"^(?:用于|供.{1,8}使用|for use in\b|used (?:for|in)\b)", s, re.I)
                                    for s in fields):
            notes.append("用途描述可能未说明对象本身的处理工艺、适用标准或技术路线")
        if shape == "route" and any(re.fullmatch(_AMOUNT, s, re.I) or number(s) is not None for s in fields):
            notes.append("仅见数量，核实本栏适用的工艺、标准或技术路线")
        if shape == "mix" and any(re.fullmatch(
                r"单一过程|生产混合|消费混合|其他|在工厂|工厂生产|中国|CN|[^,，;；]+(?:设计情景|厂)|"
                r"single process|production mix|consumption mix|at (?:the )?(?:factory|plant)|factory production",
                s, re.I) for s in fields):
            notes.append("核对混合类型和交付点是否均有说明及适用")
    elif shape == "quantitative":
        if any(_quantity_in_spec(s) or not re.search(r"\d", s)
               or re.search(r"年产量|功能单位|参考量|reference flow|functional unit", s, re.I)
               or (re.fullmatch(r"[\d.]+", s) and number(s) is not None) for s in fields):
            notes.append("区分同类对象的量化指标待核，排查把参考量或用途写作属性")
    elif shape == "year" and not re.fullmatch(r"[1-9]\d{3}", scalar(value)):
        notes.append("核实四位年份")
    elif shape == "annual" and any(
        not re.search(r"\d", s) or not re.search(r"年|/a\b|yr\b|annual|year", s, re.I)
        or re.fullmatch(r"[\d\s.,万亿]+(?:年|/a|/yr|/year)|(?:年产量?|年度)\s*[\d\s.,万亿]+", s, re.I)
        for s in fields
    ):
        notes.append("年量数值、单位和期间待核")
    elif shape == "number" and number(value) is None:
        notes.append("不是可核实的有限数值，核实是否有参数或公式")
    elif shape == "direction" and scalar(value).casefold() not in {"input", "output", "输入", "输出"}:
        notes.append("方向无法识别")
    elif shape == "flow_type" and scalar(value) not in {
            "Product flow", "Elementary flow", "Waste flow", "Other flow", "产品流", "废物流", "基本流", "其他流"}:
        notes.append("流类型无法识别")
    elif shape == "cas" and not re.fullmatch(r"\d{2,7}-\d{2}-\d", scalar(value)):
        notes.append("CAS 号格式待核")
    elif shape == "version" and not re.fullmatch(r"\d{2}\.\d{2}\.\d{3}", scalar(value)):
        notes.append("版本格式待核")
    elif shape == "timestamp":
        try:
            datetime.fromisoformat(scalar(value))
        except ValueError:
            notes.append("系统时间格式待核")
    elif shape == "uri" and not re.match(r"^[a-zA-Z][\w+.-]*:", scalar(value)):
        notes.append("永久地址能否定位到本版本待核")
    elif shape == "boolean" and str(value).lower() not in {"yes", "no", "true", "false", "是", "否", "0", "1"}:
        notes.append("声明值待核")
    return notes


def _reference_context(kind: str, body: dict, info: str) -> tuple[str, list[str], Counter]:
    table, child, ref = {
        "flow": ("flowProperties", "flowProperty", "referenceToReferenceFlowProperty"),
        "process": ("exchanges", "exchange", "referenceToReferenceFlow"),
        "model": ("technology", "processes", "referenceToReferenceProcess"),
        "unitgroup": ("units", "unit", "referenceToReferenceUnit"),
    }.get(kind, ("", "", ""))
    if not table:
        return "", [], Counter()
    info_row = as_dict(body.get(info))
    collection = as_dict(body.get(table)).get(child)
    if kind == "model":
        collection = as_dict(as_dict(info_row.get(table)).get(child)).get("processInstance")
    refs = items(as_dict(info_row.get("quantitativeReference")).get(ref))
    targets = [scalar(x) for x in refs]
    counts = Counter(scalar(as_dict(x).get("@dataSetInternalID", as_dict(x).get("dataSetInternalID")))
                     for x in items(collection))
    return ref, targets, counts


_NET_HEAT = re.compile(r"净热值|低位(?:发)?热值|net calorific value|lower heating value|\b(?:LHV|NCV)\b", re.I)
_GROSS_HEAT = re.compile(r"高位(?:发)?热值|总热值|gross calorific value|higher heating value|\b(?:HHV|GCV)\b", re.I)


def heat_basis(text: str) -> str:
    net, gross = bool(_NET_HEAT.search(text)), bool(_GROSS_HEAT.search(text))
    if net == gross:
        return ""
    return "net" if net else "gross"


def conflicting_net_heat(info: dict, row: dict, mean: Decimal) -> str | None:
    """Compare a stated specific energy only with an explicitly named net heating value."""
    ref = as_dict(row.get("referenceToFlowPropertyDataSet"))
    labels = texts(ref.get(_key(ref, "common:shortDescription")))
    if heat_basis(" ".join(labels)) == "net":
        name = as_dict(as_dict(info.get("dataSetInformation")).get("name"))
        for s in texts(name.get("flowProperties")):
            if heat_basis(s) != "net":
                continue
            values = re.findall(r"(?<![\d.,])\d+(?:\.\d+)?(?=\s*MJ\s*/\s*kg(?![A-Za-z]))", s, re.I)
            if len(values) == 1 and number(values[0]) != mean:
                return values[0]
    return None


def _factor_cues(info: dict, row: dict, mean: Decimal) -> list[str]:
    stated = conflicting_net_heat(info, row, mean)
    if stated is not None:
        return [f"名称栏低位热值 {stated} MJ/kg 与属性系数 {mean} 不同，核实质量基准、单位和收到基或干基"]
    if mean == 1:
        return ["非参考属性也为 1，核实每参考单位的换算关系及依据"]
    return []


def _allocation_cues(body: dict) -> dict[str, list[str]]:
    """The legacy form allocates across outputs. The new form allocates each exchange."""
    rows = list(walk(body, ["exchanges", "exchange[]"], "/processDataSet", body))
    outputs = Counter()
    identifiers = Counter()
    declared = []
    for path, exchange, _, _ in rows:
        row = as_dict(exchange)
        is_output = scalar(row.get("exchangeDirection")).casefold() in {"output", "输出"}
        identifier = scalar(row.get(_key(row, "@dataSetInternalID")))
        identifiers[identifier] += 1
        if is_output:
            outputs[identifier] += 1
        allocation = as_dict(row.get("allocations")).get("allocation")
        if allocation in (None, [], {}):
            continue
        targets, shares = [], []
        for entry in items(allocation):
            data = as_dict(entry)
            targets.append(scalar(data.get(_key(data, "@internalReferenceToCoProduct"))))
            raw = scalar(data.get(_key(data, "@allocatedFraction")))
            shares.append(number(raw.removesuffix("%").removesuffix("％").strip()))
        declared.append((path + "/allocations/allocation", is_output, targets, shares))
    if not declared:
        return {}
    legacy = [not any(targets) for _, _, targets, _ in declared]
    if any(legacy) and not all(legacy):
        return {path: ["新旧分配格式混用，先核对分配对象与适用口径"] for path, *_ in declared}

    def valid(values):
        if any(v is None or not 0 <= v <= 100 for v in values):
            return False
        # Match the percentage tolerance of the platform editor.
        return abs(sum(values) - 100) <= Decimal("0.0010000001")

    result = {}
    if all(legacy):
        inputs = [path for path, output, _, _ in declared if not output]
        if inputs:
            return {path: ["未标目标的旧式分配只适用于产出，核查分配对象"] for path in inputs}
        if not valid([v for _, _, _, shares in declared for v in shares]):
            return {path: ["旧式分配的各产出比例取值或合计待核"] for path, *_ in declared}
        return {}
    for path, _, targets, shares in declared:
        notes = []
        if (not all(targets) or len(set(targets)) != len(targets)
                or any(outputs[k] != 1 or identifiers[k] != 1 for k in targets)):
            notes.append("分配对象编号缺失、重复或未唯一指向产出")
        if not valid(shares):
            notes.append("分配比例取值或合计待核，核对百分数和舍入")
        result[path] = notes
    return result


def _variables(info: dict) -> list[dict]:
    return [v for v in items(as_dict(info.get("mathematicalRelations")).get("variableParameter"))
            if isinstance(v, dict)]


def _matching_variables(info: dict, name: str) -> list[dict]:
    return [v for v in _variables(info) if scalar(v.get("@name", v.get("name"))) == name]


def _variable_value(row: dict) -> tuple[Decimal | None, str]:
    """Read direct values and literal quotients only. Never run an input expression."""
    mean = number(row.get("meanValue"))
    if _state(row.get("formula"), "text") != "present":
        return mean, ""
    token = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
    match = re.fullmatch(rf"({token})(?:\s*/\s*({token}))?", scalar(row.get("formula")))
    if match:
        a, b = number(match[1]), number(match[2] or "1")
        if b == 0:
            return None, "参数公式分母为零，核对当前取值"
        if a is not None and b is not None:
            try:
                result = a / b
                if result.is_zero() and not a.is_zero():
                    return None, "参数公式超出数值范围，需核实量级"
                if mean is not None and abs(mean - result) > abs(result) * Decimal("1e-9"):
                    return None, "参数公式结果与参数平均值不同，核对舍入及当前情景"
                return result, ""
            except DecimalException:
                return None, "参数公式超出数值范围，需核实量级"
    return None, "需复核变量公式或当前情景的变量值"


def _relations(kind: str, info_row: dict, path: str, value: Any, row: dict, context: tuple) -> list[str]:
    ref, targets, counts = context
    notes = []
    parameter = kind == "process" and "/variableParameter/" in path
    if parameter and path.endswith(("/@name", "/name")):
        if len(_matching_variables(info_row, scalar(value))) > 1:
            notes.append("参数名称重复，按同一过程内的引用核对")
        if re.match(r"^(?:单位|unit)\s*[:：]", scalar(value), re.I):
            notes.append("参数名称疑似单位说明，核对变量标识和清单引用")
    if parameter and path.endswith("/formula"):
        _, note = _variable_value(row)
        if note:
            notes.append(note)
    if path.endswith("accessRestrictions") and any(re.search(
            r"(?:仅供|仅限).{0,18}(?:内部|研究|学术)|不得公开|仅限本地|"
            r"\b(?:for (?:internal|research|academic) use only|local (?:[a-z]+ ){0,3}draft)\b", text, re.I
    ) for text in texts(value)):
        notes.append("声明了受限使用范围或本地草稿，审核方核实本次申请的用途和可见范围")
    if path.endswith(("/@dataSetInternalID", "/dataSetInternalID", "/" + ref, "/meanValue")):
        if path.endswith(("/@dataSetInternalID", "/dataSetInternalID")) and counts[scalar(value)] > 1:
            notes.append("内部编号重复")
        if path.endswith("/" + ref):
            if kind != "process" and len(targets) != 1:
                notes.append("应且仅应指定一项定量参考")
            if len(set(targets)) != len(targets) or any(not t or counts[t] != 1 for t in targets):
                notes.append("参考指针未唯一命中目标行")
        if path.endswith("/meanValue"):
            key = scalar(row.get("@dataSetInternalID", row.get("dataSetInternalID")))
            if (kind in {"flow", "unitgroup"} and key and targets == [key]
                    and counts[key] == 1 and number(value) not in (None, 1)):
                notes.append("参考项自身换算系数不等于 1")
            low, high, mean = (number(row.get(k)) for k in ("minimumValue", "maximumValue", "meanValue"))
            if (kind == "flow" and key and len(targets) == 1 and key != targets[0]
                    and counts[targets[0]] == counts[key] == 1 and mean is not None):
                notes.extend(_factor_cues(info_row, row, mean))
            if ((low is not None and high is not None and low > high)
                    or (mean is not None and ((low is not None and mean < low)
                                              or (high is not None and mean > high)))):
                notes.append(("参数" if parameter else "属性") + "区间倒置或平均值超出上下限")
    if (kind == "process" and path.endswith("/referenceToVariable")
            and len(_matching_variables(info_row, scalar(value))) != 1):
        notes.append("引用的变量未在本过程唯一定位")
    if kind == "process" and path.endswith("/resultingAmount"):
        a, b = number(row.get("meanAmount")), number(value)
        variable = scalar(row.get("referenceToVariable"))
        if variable:
            matching = _matching_variables(info_row, variable)
            if len(matching) != 1:
                notes.append("引用的变量未在本过程唯一定位")
            else:
                factor, note = _variable_value(matching[0])
                if factor is None:
                    notes.append(note or "需复核变量公式或当前情景的变量值")
                elif a is not None and b is not None:
                    try:
                        if a * factor != b:
                            notes.append("结果量与平均量乘变量值不一致，核对情景与舍入")
                    except DecimalException:
                        notes.append("变量计算超出数值范围，需核实量级")
        elif a is not None and b is not None and a != b:
            notes.append("未见变量但平均量与结果量不同，核对精度和换算")
        low, high = number(row.get("minimumAmount")), number(row.get("maximumAmount"))
        if (low is not None and high is not None and low > high) or (
            b is not None and ((low is not None and b < low) or (high is not None and b > high))
        ):
            notes.append("交换量区间倒置或结果量超出上下限")
    if kind == "process" and path.endswith("/dataDerivationTypeStatus"):
        if scalar(value) in ("Missing important", "Missing unimportant") and number(row.get("meanAmount")) not in (None, 0):
            notes.append("标记为缺失却有非零平均量，核对取得方式和缺失状态")
    if path.endswith("referenceToPrecedingDataSetVersion"):
        data = as_dict(info_row.get("dataSetInformation"))
        uid = scalar(data.get(_key(data, "common:UUID")))
        version = scalar(row.get(_key(row, "common:dataSetVersion")))
        for item in items(value):
            prior = as_dict(item)
            previous_id = scalar(prior.get(_key(prior, "@refObjectId")))
            previous_version = scalar(prior.get(_key(prior, "@version")))
            if uid and previous_id and previous_id != uid:
                notes.append("上版引用指向不同标识，核对是派生、复制还是原流修订，并查可复用差异")
            elif uid and version and previous_id == uid and previous_version == version:
                notes.append("上版引用指向当前版本自身")
    if path.endswith("/uncertaintyDistributionType") and value == "log-normal":
        centre = number(row.get("resultingAmount" if kind == "process" and not parameter else "meanValue"))
        if centre is not None and centre <= 0:
            notes.append("对数正态分布的中心值应为正，核实数值与分布")
    if path.endswith("/relativeStandardDeviation95In") and number(value) is not None and number(value) < 0:
        notes.append("相对标准偏差为负，核实不确定性参数、来源及单位")
    if path.endswith("dataSetValidUntil"):
        time = as_dict(info_row.get("time"))
        start = number(time.get(_key(time, "common:referenceYear")))
        end = number(value)
        if start is not None and end is not None and end < start:
            notes.append("有效期早于代表年份")
    return notes


def _treatment_cues(body: dict, path: str, value: Any) -> list[str]:
    if path.endswith("/percentageSupplyOrProductionCovered"):
        pct = number(value)
        return ["供应或生产覆盖率超出 0 至 100，核实分母和百分数"] if pct is not None and not 0 <= pct <= 100 else []
    if not path.endswith(("/dataTreatmentAndExtrapolationsPrinciples", "/common:generalComment",
                          "/dataSetInformation/generalComment", "/useAdviceForDataSet")):
        return []
    modelling = as_dict(body.get("modellingAndValidation"))
    sources = as_dict(modelling.get("dataSourcesTreatmentAndRepresentativeness"))
    methods = as_dict(modelling.get("LCIMethodAndAllocation"))
    annual = sources.get("annualSupplyOrProductionVolume")
    content = "\n".join(texts(value))
    notes = []
    if _state(annual, "annual") == "present" and re.search(
        r"年(?:供应量|生产量|产量)(?:或生产量)?(?:字段|栏位?|项)?(?:已|仍|为)?(?:留空|为空|未填|空白)"
        r"|annual(?:SupplyOrProductionVolume| (?:supply|output|production)(?: volume)?)(?: field)?"
        r"\s+(?:is\s+)?(?:left\s+)?(?:empty|blank)", content, re.I
    ):
        notes.append("年量已有值，本栏却提到留空，核对是否为旧版或其他统计范围")
    approaches = texts(methods.get("LCIMethodApproaches"))
    if approaches == ["Allocation - mass"] and re.search(
        r"(?:按|采用|基于)(?:能量|热值|体积|经济价值|市场价值)分配"
        r"|\b(?:energy|economic|volume)[ -](?:based )?allocation\b", content, re.I
    ):
        notes.append("建模方法选质量分配，本栏涉及另一分配依据，核对环节、分配表和实际比例")
    return notes


def field_records(raw: dict, *, specs: list[dict] | None = None) -> list[dict]:
    """Materialize one row per applicable location. Keep optional blanks out of the ledger."""
    kind, body = unpack(raw)
    root, info = ROOTS[kind]
    if specs is None:
        specs = load_rule_catalog(kind)[FIELD_RULE]["field_specs"]
    records = []
    context = _reference_context(kind, body, info)
    allocations = _allocation_cues(body) if kind == "process" else {}
    for spec in specs:
        if kind not in spec["applies_to"]:
            continue
        path = spec["path"].replace("$info", info)
        shape, mode = spec["shape"], spec["requirement"]
        for key, value, parent, pointer in walk(body, path.split("."), "/" + root, body):
            state = _state(value, shape)
            if state in {"absent", "null", "empty"}:
                if mode == "optional":
                    continue
                if mode == "conditional":
                    if "variableParameter[]" in path:
                        if not _variables(as_dict(body.get(info))):
                            continue
                        if path.endswith("meanValue") and _state(parent.get("formula"), "text") == "present":
                            continue
                    if "compliance[]" in path and not as_dict(
                            as_dict(body.get("modellingAndValidation")).get("complianceDeclarations")
                    ).get("compliance"):
                        continue
                    if path.endswith(("minimumValue", "maximumValue", "minimumAmount", "maximumAmount")) and parent.get(
                            "uncertaintyDistributionType") not in ("uniform", "triangular"):
                        continue
                    if path.endswith("functionalUnitOrOther") and parent.get("@type") == "Reference flow(s)":
                        continue
            notes = []
            if state == "present":
                notes = _cues(shape, value, parent, kind)
                notes.extend(_relations(kind, as_dict(body.get(info)), key, value, parent, context))
                if kind == "process":
                    notes.extend(_treatment_cues(body, key, value))
                if shape == "allocation":
                    notes.extend(allocations.get(key, []))
            elif state == "placeholder":
                notes = ["仅有占位或不适用表述，核对适用性和等效依据"]
            elif mode == "required":
                notes = ["核心栏位未见可读内容，核对原始契约及等效证据"]
            elif mode == "form":
                notes = ["表单字段未见内容，核对适用版本与等效依据，不据此直接退回"]
            elif mode == "system":
                notes = ["核对系统生成、导出范围及身份依据"]
            elif mode == "conditional":
                notes = ["核实适用条件和替代依据"]
            records.append({"path": key, "pointer": pointer, "label": spec["label"],
                            "meaning": spec["meaning"],
                            "requirement": mode, "state": state, "cues": notes,
                            "value": None if value is _MISSING else value})
    return records


def field_review(raw: dict, *, specs: list[dict] | None = None,
                 classification_terms: list[str] | None = None) -> dict:
    kind, body = unpack(raw)
    rows = field_records(raw, specs=specs)
    review = {"dataset_type": kind, "body_sha256": digest(body), "rule_id": FIELD_RULE,
              "status": "precheck", "states": dict(Counter(r["state"] for r in rows)),
              "cue_count": sum(bool(r["cues"]) for r in rows), "fields": rows}
    if kind in {"process", "model", "flow"}:
        info = as_dict(body.get(ROOTS[kind][1]))
        data = as_dict(info.get("dataSetInformation"))
        codes = _classification_values(data.get("classificationInformation"))
        names = texts(as_dict(data.get("name")).get("baseName"))
        synonyms = texts(data.get(_key(data, "common:synonyms")))
        terms = [part.strip() for text in names + synonyms for part in re.split("[;；|\n]", text)
                 if part.strip() and not _placeholder(part.strip(), "base")]
        review["classification"] = classification_lookup(kind, codes, terms + (classification_terms or []))
    return review
