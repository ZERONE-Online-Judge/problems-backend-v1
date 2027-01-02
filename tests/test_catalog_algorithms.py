import json

from fastapi.testclient import TestClient

from problems_service import solved_metadata
from problems_service.config import settings
from problems_service.db import connect, init_db
from problems_service.main import app
from problems_service.publications import parse_statement


def test_example_placeholder_is_not_an_explanation():
    notes = ["공식 예제", "예제", "Official sample 1", "공식 예제와 달리 2를 더한다.", "예제에서 $a=3$이다."]
    examples = [{"input": "", "output": "공식 예제", "note": t} for t in notes]
    raw = "<!--ZOJ_META:" + json.dumps({"examples": examples}) + "-->\n본문"
    items = parse_statement(raw, lambda s: s)["examples"]
    assert [i["note"] for i in items] == ["", "", "", *notes[3:]]
    assert all(i["input"] == "" and i["output"] == "공식 예제" for i in items)


def test_public_algorithm_filters_and_spoilers(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "core_judge_api_url", None)
    init_db()
    doc = json.dumps({"title": "문제", "time_limit_ms": 1000, "memory_limit_mb": 128})
    with connect() as db:
        db.executemany("""
            INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,author_name,
                                     title,document,judge_spec,status,requested_at,reviewed_at)
            VALUES (?, ?, ?, 1, ?, 'a', 'author', ?, ?, '{}', ?, '2026-01-01', ?)
        """, [(i, kind, key, str(i), f"문제 {i}", doc, state, None if state == "pending" else "2026-01-02")
              for i, kind, key, state in [(1, "editor", "one", "approved"), (2, "contest", "two", "approved"),
                                          (3, "editor", "three", "pending"), (4, "editor", "two", "approved")]])
    client = TestClient(app)
    assert client.get("/api/problems/1").json()["algorithms"] == []
    with connect() as db:
        db.executemany("UPDATE publications SET document=json_set(document,'$.algorithm_ids',json(?)) WHERE id=?",
                       [(json.dumps(tags), pid) for pid, tags in [(1, ["strings", "dp", "dp", "bad"]),
                                                                  (2, ["dp"]), (3, ["dp", "strings"])]])
    assert {"id": "dp", "label": "다이나믹 프로그래밍"} in client.get("/api/problem-algorithms").json()
    assert [t["id"] for t in client.get("/api/problems/1").json()["algorithms"]] == ["strings", "dp"]
    base = "/api/problems?algorithm=dp,strings"
    exact = client.get(base).json()
    assert exact["total"] == 1 and exact["items"][0]["id"] == "1"
    assert "algorithms" not in exact["items"][0]
    partial = client.get(base + "&algorithm_match=any&limit=1&offset=1").json()
    assert partial["total"] == 2 and partial["items"][0]["id"] == "2"
    assert client.get(base + "&q=2").json()["total"] == 0
    assert client.get(base + "&state=solved").status_code == 401
    assert client.get("/api/problems?algorithm=not_a_tag").status_code == 422
    assert client.get("/api/problems/random?algorithm=dp,strings").json()["id"] == "1"
    # Editor and solved.ac may each supply part of an all-match.
    feed = [(1, 6, ["string", "impl", "implementation"]), (2, 0, ["string"]), (3, 6, ["impl"])]
    monkeypatch.setattr(solved_metadata, "rows", lambda numbers=None: [
        solved_metadata.ProblemMetadata(pid, 320000 + pid, level, tags)
        for pid, level, tags in feed if numbers is None or pid in numbers
    ])
    assert [t["id"] for t in client.get("/api/problems/1").json()["algorithms"]] == [
        "strings", "dp", "implementation"]
    assert client.get(base).json()["total"] == 2
    assert client.get(base + "&topic=implementation").json()["total"] == 1
    assert client.get("/api/problems?algorithm=implementation,dp&algorithm_match=any").json()["total"] == 2
    assert client.get("/api/problems/random?algorithm=implementation,dp").json()["id"] == "1"
    counts = {item["id"]: item["problem_count"] for item in client.get("/api/algorithm-topics").json()["items"]}
    assert counts == {"strings": 2, "dp": 2, "implementation": 1}
    feed[:] = [(2, 0, ["string", "new-remote-name"])]
    assert [t["id"] for t in client.get("/api/problems/1").json()["algorithms"]] == ["strings", "dp"]
    assert client.get("/api/problems/2").json()["solved_tags"] == ["new-remote-name"]
    assert client.get("/api/problems?algorithm=implementation").json()["total"] == 0
    feed.clear()
    assert client.get(base).json()["total"] == 1
    with connect() as db:
        db.execute("UPDATE publications SET document=json_set(document,'$.algorithm_ids',json_array('geometry')) WHERE id=1")
    assert client.get(base).json()["total"] == 0


def test_catalog_aliases_are_unambiguous_and_resolve_to_a_stable_id():
    from problems_service.catalog_algorithms import canonical_ids
    options = TestClient(app).get("/api/problem-algorithms?details=true").json()
    assert len(options) >= 400
    for choice in options:
        for name in [choice["label"], choice["id"], *choice["aliases"]]:
            assert canonical_ids([name]) == [choice["id"]]
    assert canonical_ids(["ＤＰ", "동적 계획법", "동적계획법", "Dynamic-Programming"]) == ["dp"]
    assert canonical_ids(["", {"invalid": 1}, None, "알 수 없는 분류"]) == []


def test_imported_editor_labels_resolve_to_one_catalog_choice_each():
    from problems_service import algorithm_topics, catalog_algorithms

    alternatives = {
        "constructive": ["구성적"],
        "tree_dp": ["트리에서의 다이나믹 프로그래밍"],
        "digit_dp": ["자릿수를 이용한 다이나믹 프로그래밍"],
        "conn_profile_dp": ["커넥션 프로파일을 이용한 다이나믹 프로그래밍"],
        "big_integer": ["임의 정밀도", "임의 정밀도 연산", "임의 정밀도 / 큰 수 연산"],
        "modular_inverse": ["모듈러 곱셈 역원"],
        "interpolation": ["보간법"],
        "point_in_polygon": ["점의 위치 판정"],
    }
    choices = TestClient(app).get("/api/problem-algorithms?details=true").json()
    options = {row["id"]: row for row in choices}
    for key, names in alternatives.items():
        assert set(names) <= set(options[key]["aliases"])
        assert catalog_algorithms.canonical_ids([options[key]["label"], *names]) == [key]

    for key, label, topic in [
        ("spatial_partitioning", "공간 분할", "geometry"),
        ("tournament_graph", "토너먼트 그래프", "graph"),
    ]:
        assert options[key]["label"] == label
        assert catalog_algorithms.canonical_ids([label, key.replace("_", " ")]) == [key]
        assert topic in algorithm_topics.BY_TAG[key]
        assert label in algorithm_topics.TOPICS[topic]["keywords"]


def test_solved_catalog_keys_have_a_searchable_zoj_classification():
    from problems_service import algorithm_topics, catalog_algorithms

    # Partner keys from https://solved.ac/ko/tags, including keys beginning with digits.
    keys = """
        math impl ds graph dp greedy string brute graph_traversal sort adhoc geom tree number_theory set
        segtree binary_search construct arithmetic prefix_sum sim combinatorics casework bfs bitmask
        shortest_path dfs hashset dijkstra sweep dsu backtrack tree_dp pq parametric_search parse game
        treeset dnc prob stack two_pointer bit_dp lazyprop flow prime_test offline exp_squaring knapsack dag
        value_compress big recursion grid_graph euclidean linalg mst toposort precompute parity hull
        prime_sieve incl_excl bipartite_matching traceback lca sparse_table hash modinv random scc
        floyd_warshall small_to_large line_intersect fft deque sqrt_decomp trie calculus prime_factor
        diff_array 3d_geom heuristic window ett ternary_search suffix_array mcmf sprague_grundy cht lis
        pythagorean centroid bitset cycle_decomp exp_linearity mitm bipartite_graph kmp hld gaussian_elim
        s_t_mincut poly_area euler_path centroid_decomp physics flood_fill 01_bfs flt pigeonhole func_graph
        articulation queue invariant 2sat deque_trick rerooting tsp angle_sort tree_diameter digit_dp
        euler_phi crt genfunc linked_list harmonic pst bcc planar_graph point_in_convex max_subarr mo
        bellman_ford dnc_opt cactus ext_euclidean sos splay_tree pbs hpi vef calipers lcs pollard_rho regex
        slope_trick miller_rabin multi_segtree manacher aho_corasick cartesian_tree deque_dp mergesort_tree
        mobius_inversion point_in_nonconvex sa tree_isomorphism hall lichao xor_basis conn_profile_dp
        rabin_karp linkcut numerical_analysis stat tree_compress aliens berlekamp geom_bool offline_dyn_conn
        z hungarian lp cdq lucas beats circulation poly_interpol dual voronoi bulldozer green
        enclosing_circle general_matching discrete_log dual_graph matroid monotone_queue_opt pick
        suffix_tree hyper_geom kitamasa utf8 burnside degree_seq diff_cryptanalysis dominator_tree
        tree_decomp bidi_search discrete_sqrt dial pisano top_tree dancing_links knuth_x lgv palindrome_tree
        rope floor_sum gradient_descent kinetic_segtree stable_marriage bayes birthday bitset_lcs delaunay
        multipoint_eval knuth chordal_graph hirschberg directed_mst fps lte stoer_wagner hackenbush
        majority_vote rbtree a_star discrete_kth treewidth
    """.split()
    assert len(set(keys)) == 230
    for key in keys:
        [tag] = catalog_algorithms.canonical_ids([key])
        assert tag in algorithm_topics.BY_TAG, key


def test_topic_totals_follow_the_catalog_with_duplicate_tags_overrides_and_private_progress(monkeypatch, tmp_path):
    from problems_service.auth import ProblemsUser, optional_problems_user
    from problems_service.algorithm_topics import TOPICS
    assert len({topic['section'] for topic in TOPICS.values()}) == 8
    assert len(TOPICS) >= 50
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "core_judge_api_url", None)
    init_db()
    with connect() as db:
        for pid, status, tags in [(1, 'approved', ['shortest_path', 'dijkstra', 'graph']),
                                  (2, 'approved', ['dijkstra', 'bellman_ford']),
                                  (3, 'pending', ['shortest_path']), (4, 'approved', []), (5, 'rejected', ['graph'])]:
            doc = {'time_limit_ms': 1000, 'memory_limit_mb': 128}
            if tags is not None:
                doc['algorithm_ids'] = tags
            db.execute("""INSERT INTO publications(id,source_kind,source_id,source_revision,digest,author_id,
                          author_name,title,document,judge_spec,status,requested_at)
                          VALUES (?,'editor',?,1,'abc','a','author',?,?,'{}',?,'now')""",
                       (pid, str(pid), f'문제 {pid}', json.dumps(doc), status))
        for pid, score in [(1, 15), (2, 14)]:
            revision = db.execute("""INSERT INTO problem_revisions
                (problem_id,number,digest,asset_digest,document_digest,title,document,judge_spec,actor,reason,source,created_at)
                VALUES(?,2,'d','a','t','제목','{}',?,'admin','test','editor','now')""",
                (pid, json.dumps({"subtasks": [{"points": 8}, {"points": 7}]}))).lastrowid
            for attempt in range(2):
                db.execute("""INSERT INTO submissions(id,problem_id,account_id,language,source_code,status,created_at,
                              updated_at,score,problem_revision_id)
                              VALUES(?,?,'solver','cpp17','','wrong_answer','now','now',?,?)""",
                           (f'{pid}-{attempt}', pid, score, revision))

    client = TestClient(app)
    assert client.get('/api/problems/4').json()['algorithms'] == []
    def topics():
        res = client.get('/api/algorithm-topics')
        assert res.status_code == 200 and 'no-store' in res.headers['cache-control']
        return {t['id']: t for t in res.json()['items']}

    visible = topics()
    assert {k: t['problem_count'] for k, t in visible.items()} == {'graph': 1, 'shortest_path': 2}
    assert 'solved_count' not in visible['graph'] and '다익스트라' in visible['shortest_path']['keywords']
    base = '/api/problems?topic=shortest_path'
    result = client.get(base + '&sort=difficulty_asc').json()
    assert result['total'] == 2 and result['topic_title'] == '최단 경로'
    assert all('algorithms' not in row for row in result['items'])
    assert client.get(base + '&algorithm=graph').json()['total'] == 1
    assert client.get('/api/problems/random?topic=shortest_path&algorithm=graph').json()['id'] == '1'
    for route in ['/api/problems', '/api/problems/random']:
        assert client.get(route + '?topic=invalid').status_code == 422
    monkeypatch.setitem(app.dependency_overrides, optional_problems_user,
                        lambda: ProblemsUser(account_id='solver', handle='solver'))
    assert topics()['shortest_path']['solved_count'] == 1
    assert client.get(base + '&state=unsolved').json()['items'][0]['id'] == '2'
    monkeypatch.setitem(app.dependency_overrides, optional_problems_user,
                        lambda: ProblemsUser(account_id='other', handle='other'))
    assert topics()['shortest_path']['solved_count'] == 0
    with connect() as db:
        db.execute("UPDATE publications SET status='rejected' WHERE id=1")
    assert set(topics()) == {'shortest_path'}
