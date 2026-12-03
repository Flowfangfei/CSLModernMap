"""End-to-end simulated navigation on an offline-exported city (car_access / car_speed consumers)."""
from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest

from csmodernmap.cmm import MapDocument
from csmodernmap.cs2_offline.document import build_document, validate_document
from csmodernmap.services.navigation import compile_navigation

ROOT = Path(__file__).resolve().parents[2]
VIEWER = ROOT / "dev/CSLModernMapRenderer/viewer"
PROFILE = "car-balanced"


@pytest.fixture(scope="module")
def package(save_game):
    metadata = {"cityName": "昭平", "simulationDate": {"year": 2030, "month": 0, "hour": 3, "minute": 57}}
    report = build_document(save_game, metadata)
    document, errors = validate_document(report.city_json)
    assert errors == []
    return compile_navigation(document), document, report.city_json


def test_navigation_graph_is_complete_and_directed(package):
    graph, document, _ = package
    assert graph["capabilities"] == {
        "directedRoads": "complete", "carAccess": "complete", "turnRules": "missing",
        "walkingGraph": "bidirectional-roads", "speedModel": "available", "transitOrder": "exported",
    }
    diagnostics = graph["diagnostics"]
    assert diagnostics["roadCount"] == 3416
    # CS2 的道路曲线端点落在路口范围内：这些端点用节点位置补齐而不是剔除
    assert diagnostics["endpointGeometryAdjusted"] == 1394
    assert "endpoint_geometry_mismatch" not in diagnostics["excluded"]
    assert diagnostics["edgeCount"] == 3416 + 2296          # 每条道路一个方向 + 双向道路的反向
    assert diagnostics["speedLimitDirections"] == diagnostics["edgeCount"]
    assert diagnostics["excluded"].get("car_access_unknown", 0) == 0
    assert diagnostics["excluded"].get("invalid_car_access", 0) == 0
    assert diagnostics["weakComponents"] < 40
    assert diagnostics["trafficDirections"] > 4000            # 车道级拥堵参与耗时
    # 单向道路只有一条方向边
    oneway = next(road for road in document.networks
                  if road.name == "Highway Oneway - 2 lanes" and road.car_access["backward"] == "forbidden")
    ids = {edge["id"] for edge in graph["edges"] if edge["geometryRef"] == str(oneway.id)}
    assert ids == {f"road:{oneway.id}:f"}
    edge = next(e for e in graph["edges"] if e["id"] == f"road:{oneway.id}:f")
    assert edge["directionEvidence"] == "cs2-native-lanes-v1"
    # 单位成本 = 参考速度/限速 ×（1 + 拥堵权重·jam²）× 道路等级系数
    model = graph["costModel"]
    samples = [edge] + [e for e in graph["edges"] if e["level"] == "BRANCH" and e["congestion"] is not None][:1]
    for sample in samples:
        expected = model["referenceSpeedMps"] / sample["speedLimitMps"]
        expected *= 1 + model["congestionWeight"] * sample["congestion"] ** 2
        expected *= model["roadLevelFactors"].get(sample["level"], 1.0)
        assert sample["recommendedCostPerMeter"] == pytest.approx(expected, rel=1e-6)


@pytest.fixture(scope="module")
def node_router(tmp_path_factory):
    if not shutil.which("node") or not (VIEWER / "node_modules/typescript").exists():
        pytest.skip("Viewer Node dependencies are required")
    target = tmp_path_factory.mktemp("navigation-node")
    setup = r"""
const fs = require('node:fs'), path = require('node:path'), {pathToFileURL} = require('node:url');
const viewer = process.argv[1], output = process.argv[2];
const ts = require(path.join(viewer, 'node_modules/typescript'));
const modules = {'ngraph.graph': 'ngraph.graph/index.js', 'ngraph.path': 'ngraph.path/dist/ngraph.path.es.js', 'flatbush': 'flatbush/index.js'};
for (const name of ['types', 'geometry', 'itinerary', 'candidates', 'router']) {
  const source = fs.readFileSync(path.join(viewer, 'src/routing', name+'.ts'), 'utf8');
  let code = ts.transpileModule(source, {compilerOptions: {module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022}}).outputText;
  code = code.replace(/from ['"]\.\/(\w+)['"]/g, "from './$1.mjs'");
  for (const [key, value] of Object.entries(modules)) code = code.replaceAll("'"+key+"'", JSON.stringify(pathToFileURL(path.join(viewer, 'node_modules', value)).href));
  fs.writeFileSync(path.join(output, name+'.mjs'), code);
}
"""
    subprocess.run(["node", "-e", setup, str(VIEWER), str(target)], check=True, capture_output=True, text=True)
    driver = target / "query.mjs"
    driver.write_text("""
import fs from 'node:fs';
import {Router} from './router.mjs';
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const router = new Router(input.package);
const results = [];
for (const query of input.queries) {
  results.push(await (async () => {
  try { return router.route(query.origin, query.destination, false, query.profile); }
  catch (error) { return {status: 'error', code: error.code, detail: error.message}; }
  })());
}
process.stdout.write(JSON.stringify(results));
""", encoding="utf-8")

    def run(graph, queries):
        result = subprocess.run(["node", str(driver)], input=json.dumps({"package": graph, "queries": queries}),
                                text=True, encoding="utf-8", capture_output=True, check=True, timeout=60)
        return json.loads(result.stdout)

    return run


def _directed_reachable(graph):
    """沿有向边 BFS：返回（起点边，可达边列表），避免单行道造成的 NO_PATH。"""
    adjacency: dict[str, list[dict]] = {}
    for edge in graph["edges"]:
        adjacency.setdefault(edge["fromNode"], []).append(edge)
    start = graph["edges"][len(graph["edges"]) // 3]
    seen = {start["fromNode"]}
    frontier = [start["fromNode"]]
    reachable = []
    while frontier:
        node = frontier.pop()
        for edge in adjacency.get(node, ()):
            reachable.append(edge)
            if edge["toNode"] not in seen:
                seen.add(edge["toNode"])
                frontier.append(edge["toNode"])
    return start, reachable


def test_routes_follow_native_directions_and_speeds(package, node_router):
    graph, document, _ = package
    start, reachable = _directed_reachable(graph)
    assert len(reachable) > 3000                               # 单行道之外绝大部分路网有向连通
    nodes = graph["nodes"]
    far = max(reachable, key=lambda edge: math.dist(nodes[edge["fromNode"]], nodes[start["fromNode"]]))
    result = node_router(graph, [{"origin": {"geometryRef": start["geometryRef"], "fraction": 0.5},
                                  "destination": {"geometryRef": far["geometryRef"], "fraction": 0.5},
                                  "profile": PROFILE}])[0]
    assert result.get("status") != "error", result
    assert result["distanceM"] > 500
    assert result["durationSeconds"] is not None and result["durationSeconds"] > 0
    directions = {edge["id"] for edge in graph["edges"]}
    assert result["edgeIds"] and set(result["edgeIds"]) <= directions   # 只走存在方向的边
    for key in ("TRAFFIC_MISSING", "SPEED_LIMIT_MISSING"):
        assert key not in result.get("warningCodes", [])


def test_one_way_highway_is_not_driven_backwards(package, node_router):
    graph, document, city = package
    oneway = next(road for road in city["networks"]
                  if road["name"] == "Highway Oneway - 2 lanes" and road["car_access"]["backward"] == "forbidden")
    ref = str(oneway["id"])
    results = node_router(graph, [
        {"origin": {"geometryRef": ref, "fraction": 0.9}, "destination": {"geometryRef": ref, "fraction": 0.1}, "profile": PROFILE},
        {"origin": {"geometryRef": ref, "fraction": 0.1}, "destination": {"geometryRef": ref, "fraction": 0.9}, "profile": PROFILE},
    ])
    forward, backward = results[1], results[0]
    assert forward.get("status") != "error" and forward["distanceM"] > 0
    assert f"road:{ref}:f" in forward["edgeIds"]
    assert f"road:{ref}:b" not in {edge["id"] for edge in graph["edges"]}
    if backward.get("status") != "error":
        # 若能绕行回去，路程必然明显长于正向直行；否则两端点间无路
        assert backward["distanceM"] > forward["distanceM"] * 1.05 or backward["distanceM"] == 0
        assert f"road:{ref}:f" not in backward["edgeIds"] or backward["distanceM"] > forward["distanceM"] * 1.05
