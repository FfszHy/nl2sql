"""Select a question-specific slice of already authorized PostgreSQL metadata."""

import re
from collections import defaultdict, deque

from app.core.errors import AppError
from app.services.schema_service import build_schema_context

MAX_TABLES = 12
SMALL_TABLE_COLUMNS = 12
MAX_COLUMNS_PER_TABLE = 32
CATALOG_PAGE_SIZE = 24
MAX_DIRECTORY_PAGES = 48
MAX_CATALOG_CALLS = 5
MAX_CONTEXT_CHARACTERS = 40000
MAX_HOPS = 4
MAX_PATH_STATES = 1000
MAX_PATH_CHOICES = 16


def _clarify(message: str) -> None:
    raise AppError(1026, message, "schema_disclosure_clarification", 422)


def _matches(question: str, label: str) -> bool:
    label = str(label or "").strip().casefold()
    if not label:
        return False
    if label.isascii():
        return re.search(r"(?<![a-z0-9_])" + re.escape(label) + r"(?![a-z0-9_])", question) is not None
    return label in question


def _catalog_entry(table: dict) -> dict:
    name = table["table_name"]
    return {"id": name, "name": name, "description": str(table.get("table_comment") or "")[:120],
            "aliases": [str(value)[:48] for value in (table.get("business_aliases") or [])[:4]]}


def _model_pick(question: str, entries: list[dict], limit: int) -> list[str]:
    from app.services.llm_service import select_schema_tables

    selected = select_schema_tables(question, entries)
    allowed = {entry["id"] for entry in entries}
    if not isinstance(selected, list) or not selected or any(
        not isinstance(name, str) or name not in allowed for name in selected
    ):
        _clarify("暂时无法从可见目录确认所需对象。请补充业务对象、表名或字段名称。")
    names = list(dict.fromkeys(selected))
    if len(names) > limit:
        _clarify("问题涉及多个业务范围，请补充要查询的业务域或缩小范围。")
    return names


def _navigate_catalog(question: str, entries: list[dict], limit: int, budget: int) -> tuple[list[str], int]:
    # Keep model calls independent of schema size. A directory contains brief
    # recognizable examples rather than the names of every table on each page.
    if budget < 1:
        _clarify("本次目录浏览已达到上限，请明确要查询的业务对象或字段。")
    if len(entries) <= CATALOG_PAGE_SIZE:
        return _model_pick(question, entries, limit), 1
    pages = [entries[i:i + CATALOG_PAGE_SIZE] for i in range(0, len(entries), CATALOG_PAGE_SIZE)]
    if len(pages) > MAX_DIRECTORY_PAGES:
        _clarify("当前目录超过可浏览范围，请补充业务对象、表名或字段名称。")
    directory = []
    page_map = {}
    for index, page in enumerate(pages):
        page_id = f"page_{index + 1}"
        page_map[page_id] = page
        examples = [page[0], page[len(page) // 2], page[-1]]
        directory.append({"id": page_id, "name": f"{page[0]['name']} … {page[-1]['name']}",
                          "description": "；".join(f"{item['name']} {item['description'][:32]}" for item in examples),
                          "aliases": []})
    if budget < 2:
        _clarify("需要继续浏览业务目录，请补充要查询的表或字段。")
    selected_pages = _model_pick(question, directory, min(2, budget - 1))
    names = []
    for page_id in selected_pages:
        names.extend(_model_pick(question, page_map[page_id], limit))
    if len(names) > limit:
        _clarify("所选对象超过本次范围，请缩小要查询的指标或维度。")
    return names, 1 + len(selected_pages)


def _question_matches(question: str, tables: dict[str, dict]) -> tuple[set[str], dict[str, set[str]], dict]:
    table_hits = set()
    column_hits = {}
    owners = defaultdict(set)
    for name, table in tables.items():
        # Metadata authors often use "订单表" for the business object "订单".
        comment = str(table.get("table_comment") or "").strip()
        table_labels = [name, comment, *(table.get("business_aliases") or [])]
        if comment.endswith("表") and len(comment) > 2:
            table_labels.append(comment[:-1])
        if any(_matches(question, label) for label in table_labels):
            table_hits.add(name)
        column_hits[name] = set()
        for col in table.get("columns", []):
            col_name = col["name"]
            labels = [col_name, col.get("comment"), *(col.get("business_aliases") or [])]
            if col_name.endswith("_id"):
                labels.append(col_name[:-3])
            for label in labels:
                if _matches(question, label):
                    column_hits[name].add(col_name)
                    owners[str(label).casefold()].add(name)
    return table_hits, column_hits, owners


def _edges(tables: dict[str, dict], rewrite: dict) -> tuple[list[dict], set[tuple]]:
    columns = {t: {c["name"] for c in v.get("columns", [])} for t, v in tables.items()}
    found = {}
    configured = set()

    def add(left, lcols, right, rcols, cardinality, evidence, nullable=None, *, declared=False):
        if left not in columns or right not in columns or not lcols or len(lcols) != len(rcols):
            return
        if not set(lcols) <= columns[left] or not set(rcols) <= columns[right]:
            return
        key = (left, tuple(lcols), right, tuple(rcols))
        if declared:
            configured.add(key)
        if key not in found:
            found[key] = {"left_table": left, "left_columns": list(lcols),
                          "right_table": right, "right_columns": list(rcols),
                          "cardinality": cardinality or "unknown", "evidence": evidence,
                          "nullable": nullable}

    for name, table in tables.items():
        for fk in table.get("foreign_keys", []):
            if fk.get("referenced_schema") and fk["referenced_schema"] != rewrite.get("database_schema", "public"):
                continue
            add(name, fk.get("columns") or [], fk.get("referenced_table"), fk.get("referenced_columns") or [],
                fk.get("cardinality"), "database_foreign_key", fk.get("nullable"))
    for path in rewrite.get("join_paths", []):
        for edge in path.get("joins", []):
            add(edge["left_table"], edge.get("left_columns") or [edge.get("left_column")],
                edge["right_table"], edge.get("right_columns") or [edge.get("right_column")],
                edge.get("cardinality"), "configured_relationship", declared=True)
    for edge in rewrite.get("query_contract", {}).get("joins", []):
        left, right = edge["left"], edge["right"]
        add(left["table"], left["columns"], right["table"], right["columns"],
            edge.get("cardinality"), "configured_relationship", declared=True)
    return list(found.values()), configured


def _edge_key(edge: dict) -> tuple:
    return (edge["left_table"], tuple(edge["left_columns"]), edge["right_table"], tuple(edge["right_columns"]))


def _resolve_path(graph, start: str, target: str, edges: list[dict], column_hits: dict) -> tuple:
    queue = deque([(start, (start,), ())])
    paths = []
    states = 0
    while queue:
        current, visited, path = queue.popleft()
        states += 1
        if states > MAX_PATH_STATES:
            _clarify(f"{start} 与 {target} 的候选关联过多，请明确业务关系或中间表。")
        if len(path) >= MAX_HOPS:
            continue
        for neighbor, index in graph[current]:
            if neighbor in visited:
                continue
            extended = (*path, index)
            if neighbor == target:
                paths.append(extended)
                if len(paths) > MAX_PATH_CHOICES:
                    _clarify(f"{start} 与 {target} 的候选关联过多，请明确使用哪种业务关系。")
            else:
                if len(queue) + states >= MAX_PATH_STATES:
                    _clarify(f"{start} 与 {target} 的候选关联过多，请明确要使用的业务路径。")
                queue.append((neighbor, (*visited, neighbor), extended))
    if not paths:
        _clarify(f"在可见范围内无法确认 {start} 与 {target} 的关联，请补充关联字段或中间表。")
    if len(paths) == 1:
        return paths[0]

    # An explicit FK role in the question can distinguish buyer_id from payer_id.
    # Shared keys (such as id) and shared prefixes cannot resolve an ambiguity.
    role_sets = []
    for path in paths:
        role_sets.append({
            (edge["left_table"], column) for index in path for edge in [edges[index]]
            for column in edge["left_columns"] if column in column_hits[edge["left_table"]]
        })
    winners = [path for i, path in enumerate(paths)
               if all(i == j or role_sets[i] > other for j, other in enumerate(role_sets))]
    if len(winners) == 1:
        return winners[0]

    def label(path):
        return " → ".join(f"{edges[i]['left_table']}.{'/'.join(edges[i]['left_columns'])}" for i in path)

    options = " 或 ".join(label(path) for path in paths[:3])
    _clarify(f"{start} 与 {target} 有多条可行关联（{options}）。请明确要使用的业务角色或路径。")


def _select_relationships(anchors: list[str], edges: list[dict], configured: set, column_hits: dict) -> list[dict]:
    graph = defaultdict(list)
    selected = set()
    groups = {name: name for name in column_hits}

    def group(name):
        while groups[name] != name:
            name = groups[name]
        return name

    def include(index):
        edge = edges[index]
        groups[group(edge["left_table"])] = group(edge["right_table"])
        selected.add(index)

    for index, edge in enumerate(edges):
        left, right = edge["left_table"], edge["right_table"]
        graph[left].append((right, index))
        graph[right].append((left, index))
        if _edge_key(edge) in configured:
            include(index)
        elif left == right and left in anchors and set(edge["left_columns"]) & column_hits[left]:
            include(index)
    for target in anchors[1:]:
        if group(anchors[0]) != group(target):
            for index in _resolve_path(graph, anchors[0], target, edges, column_hits):
                include(index)
    return [edge for index, edge in enumerate(edges) if index in selected]


def _required_columns(rewrite: dict) -> dict[str, set[str]]:
    selected = defaultdict(set)
    contract = rewrite.get("query_contract", {})
    refs = []
    for metric in contract.get("metrics", []):
        refs.extend(metric.get("grain_keys", []))
        refs.extend(metric["source"].get("columns", []))
    for entity in contract.get("entities", []):
        refs.extend(entity.get("group_by", []))
        refs.extend(entity.get("entity_keys", []))
        refs.append(entity["output_column"])
    for analysis in contract.get("analysis", []):
        refs.extend(analysis.get("tie_keys", []))
        refs.extend(analysis.get("population_entity_keys", []))
        for ranking in analysis.get("rankings", []):
            refs.extend(ranking.get("partition_by", []))
    for item in contract.get("filters", []):
        source = item["source"]
        selected[source["table"]].add(source["column"])
    for ref in refs:
        table, column = ref.rsplit(".", 1)
        selected[table].add(column)
    for item in rewrite.get("value_mappings", []) + rewrite.get("dimensions", []) + rewrite.get("field_mappings", []):
        if item.get("table") and item.get("column"):
            selected[item["table"]].add(item["column"])
    return selected


def schema_slice(schema: list[dict], disclosure: dict) -> list[dict]:
    """Return only authorized disclosed columns and complete selected relationships."""
    columns = disclosure["selected_columns"]
    retained = {_edge_key(edge) for edge in disclosure.get("relationships", [])}
    result = []
    for table in schema:
        name = table["table_name"]
        if name not in columns:
            continue
        visible = set(columns[name])
        pk = table.get("primary_key") or []
        result.append({
            "table_name": name,
            "table_comment": table.get("table_comment") or "",
            "schema_metadata_version": table.get("schema_metadata_version"),
            "columns": [{field: col[field] for field in ("name", "type", "nullable", "comment", "business_aliases") if field in col}
                        for col in table.get("columns", []) if col["name"] in visible],
            "primary_key": pk if set(pk) <= visible else [],
            "unique_keys": [key for key in table.get("unique_keys", []) if set(key) <= visible],
            "foreign_keys": [{**fk, "cardinality": fk.get("cardinality") or "unknown", "nullable": fk.get("nullable")}
                             for fk in table.get("foreign_keys", [])
                             if (name, tuple(fk["columns"]), fk["referenced_table"], tuple(fk["referenced_columns"])) in retained],
        })
    return result


def render_schema_disclosure(schema: list[dict], disclosure: dict) -> str:
    result = [build_schema_context(schema_slice(schema, disclosure))]
    for edge in disclosure.get("relationships", []):
        if edge["evidence"] == "configured_relationship":
            pairs = [f"{edge['left_table']}.{left} = {edge['right_table']}.{right}"
                     for left, right in zip(edge["left_columns"], edge["right_columns"])]
            result.append(f"配置关联：{', '.join(pairs)}；基数={edge['cardinality']}")
    context = "\n".join(result)
    if len(context) > MAX_CONTEXT_CHARACTERS:
        _clarify("本次相关结构描述较长，请缩小要使用的字段或业务范围。")
    return context


def build_schema_disclosure(question: str, schema: list[dict], business_rewrite: dict) -> tuple[str, dict]:
    tables = {table["table_name"]: table for table in schema}
    if not tables:
        _clarify("当前没有可见数据表，请核对数据源范围。")
    question = str(business_rewrite.get("original_question") or question)
    normalized = question.casefold()
    table_hits, column_hits, owners = _question_matches(normalized, tables)
    required = _required_columns(business_rewrite)
    anchors = list(dict.fromkeys([*business_rewrite.get("required_tables", []), *required]))
    configured_tables = set(anchors)
    calls = 0
    if anchors:
        strategy = "configured"
        anchors.extend(name for name in tables if name not in anchors and _matches(normalized, name))
    else:
        strategy = "catalog_match"
        # Column-only hits can introduce a separate dimension or fact table; include
        # them only for terms that distinguish the table in the authorized catalog.
        candidates = table_hits.union(*(names for names in owners.values() if len(names) == 1))
        if candidates and len(candidates) <= MAX_TABLES:
            anchors = sorted(candidates)
        elif len(tables) == 1:
            anchors = list(tables)
        elif owners and not candidates:
            label, names = min(owners.items(), key=lambda item: len(item[1]))
            options = "、".join(sorted(names)[:4])
            _clarify(f"“{label}”出现在多个可见表（{options}），请说明要查询哪个业务对象。")
        else:
            strategy = "catalog_navigation"
            entries = [_catalog_entry(tables[name]) for name in sorted(tables)]
            anchors, calls = _navigate_catalog(question, entries, MAX_TABLES, MAX_CATALOG_CALLS)
    if not anchors or len(anchors) > MAX_TABLES or not set(anchors) <= tables.keys():
        _clarify("无法在当前可见范围确认全部必需表，请缩小业务范围或更新业务配置。")

    edges, configured = _edges(tables, business_rewrite)
    relationships = _select_relationships(anchors, edges, configured, column_hits)
    selected = set(anchors)
    for edge in relationships:
        for side in ("left", "right"):
            table = edge[side + "_table"]
            selected.add(table)
            required[table].update(edge[side + "_columns"])
    if len(selected) > MAX_TABLES:
        _clarify("查询需要的关联表超过本次范围，请缩小业务对象或补充指标口径。")

    selected_columns = {}
    for name, table in tables.items():
        if name not in selected:
            continue
        columns = [col["name"] for col in table.get("columns", [])]
        wanted = required[name] | set(table.get("primary_key") or []) | column_hits[name]
        if not wanted <= set(columns):
            _clarify(f"表 {name} 的必需字段在当前结构中不可见，请更新配置。")
        if len(columns) <= SMALL_TABLE_COLUMNS:
            wanted.update(columns)
        elif name in anchors and name not in configured_tables and not column_hits[name]:
            entries = [{"id": col["name"], "name": col["name"], "description": str(col.get("comment") or "")[:120],
                        "aliases": [str(value)[:48] for value in (col.get("business_aliases") or [])[:4]]}
                       for col in table["columns"]]
            picked, used = _navigate_catalog(f"请选出回答原问题所需的 {name} 表字段。原问题：{question}",
                                             entries, MAX_COLUMNS_PER_TABLE, MAX_CATALOG_CALLS - calls)
            calls += used
            wanted.update(picked)
            if strategy == "catalog_match":
                strategy = "catalog_navigation"
        if len(wanted) > MAX_COLUMNS_PER_TABLE:
            _clarify(f"表 {name} 需要披露的字段过多，请明确要查询的指标和维度。")
        if not wanted and columns:
            _clarify(f"已找到 {name}，请补充要查询的字段、指标或维度。")
        selected_columns[name] = [col for col in columns if col in wanted]
    disclosure = {"strategy": strategy, "catalog_calls": calls, "available_table_count": len(tables),
                  "selected_tables": list(selected_columns), "selected_columns": selected_columns,
                  "relationships": relationships}
    return render_schema_disclosure(schema, disclosure), disclosure
