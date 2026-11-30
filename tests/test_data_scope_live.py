"""
Data scopes against ClickHouse (Phase 14): inside a scope, every query on
logs_raw_mt sees only the scope's services, in subqueries and aggregates
too, and a hostile service name stays a string. Also the custom role store.
Needs migration 034 (LOGFORGE_TEST_CLICKHOUSE); skipped otherwise, unless
LOGFORGE_REQUIRE_CLICKHOUSE is set.
"""

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from test_logql_pipeline_live import _client


@pytest.fixture(scope="module")
def client():
    client = _client()
    if client is None or not client.query("EXISTS TABLE custom_roles_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse with migration 034 is required")
        pytest.skip("ClickHouse with migration 034 not reachable")
    import data_scope

    data_scope.install()
    return client


@pytest.fixture(scope="module")
def tenant(client):
    tenant = f"scope-live-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    columns = ["ts", "host", "service", "level", "msg", "trace_id", "span_id", "attrs", "status", "src_ip", "user_id",
               "ingested_at", "severity_num", "facility", "parser_version", "customer_id"]
    rows = [[now - timedelta(minutes=i), "h", service, "info", "m", "", "", json.dumps({}), 0, "", "", now, 0, 16,
             "v1", tenant] for i, service in enumerate(["auth", "auth", "payments-api", "payments-worker", "billing"])]
    client.insert("logs_raw_mt", rows, column_names=columns)
    return tenant


def services(client, tenant):
    return dict(client.query("SELECT service, count() FROM (SELECT * FROM logs_raw_mt WHERE customer_id = "
                             "{t:String}) GROUP BY service", parameters={"t": tenant}).result_rows)


def test_queries_see_only_the_scope(client, tenant):
    from data_scope import DataScope, scoped

    assert services(client, tenant) == {"auth": 2, "payments-api": 1, "payments-worker": 1, "billing": 1}
    with scoped(DataScope(services=("auth", "payments-*"))):
        assert services(client, tenant) == {"auth": 2, "payments-api": 1, "payments-worker": 1}
        total = client.query("SELECT count() FROM logs_raw_mt WHERE customer_id = {t:String}",
                             parameters={"t": tenant}).result_rows[0][0]
        assert total == 4
    with scoped(DataScope(services=())):
        assert services(client, tenant) == {}
    with scoped(DataScope(services=("x') OR 1=1 OR service IN ('billing", "a\\b", "%"))):
        assert services(client, tenant) == {}  # names are values, not SQL; % isn't a wildcard
    assert services(client, tenant)["billing"] == 1  # outside the scope again


def test_the_field_index_follows_the_scope(client, tenant):
    """field_index_mt (migration 047) is filled from the same logs, per service."""
    from data_scope import DataScope, scoped

    if not client.query("EXISTS TABLE field_index_mt").result_rows[0][0]:
        pytest.skip("migration 047 not applied")

    def indexed():
        return {r[0] for r in client.query("SELECT DISTINCT service FROM field_index_mt WHERE customer_id = {t:String}",
                                          parameters={"t": tenant}).result_rows}

    assert indexed() == {"auth", "payments-api", "payments-worker", "billing"}
    with scoped(DataScope(services=("payments-*",))):
        assert indexed() == {"payments-api", "payments-worker"}


def test_traces_metrics_events_and_alerts_follow_the_scope(client, tenant):
    from data_scope import DataScope, scoped

    now = datetime.now(timezone.utc).replace(microsecond=0)
    client.insert("traces_mt", [[str(uuid.uuid4()), "t", f"s{i}", None, "op", svc, now, now, 5, "server", "ok", None,
                                 "{}", "[]", "[]", "{}", tenant, now] for i, svc in enumerate(["auth", "billing"])],
                  column_names=["id", "trace_id", "span_id", "parent_span_id", "operation_name", "service_name",
                                "start_time", "end_time", "duration_ms", "kind", "status", "status_message",
                                "attributes", "events", "links", "resource", "customer_id", "ingested_at"])
    client.insert("security_events_mt", [[str(uuid.uuid4()), "detection", "r", "high", "new", "t", "d",
                                          json.dumps({"normalized_log": {"service": svc}}), "{}", [], "", "", "[]",
                                          now, now, tenant] for svc in ["auth", "billing", ""]],
                  column_names=["id", "event_type", "rule_id", "severity", "status", "title", "description",
                                "raw_log_data", "enrichment_data", "mitre_techniques", "assigned_to",
                                "investigation_notes", "artifacts", "created_at", "updated_at", "customer_id"])
    client.insert("alert_instances_mt", [[str(uuid.uuid4()), "r", "triggered", now, None, None, None, "{}", "{}", 0,
                                          None, tenant]],
                  column_names=["id", "rule_id", "status", "triggered_at", "resolved_at", "acknowledged_by",
                                "acknowledged_at", "trigger_data", "resolution_data", "escalation_level",
                                "next_escalation", "customer_id"])

    def count(table):
        return client.query(f"SELECT count() FROM {table} WHERE customer_id = {{t:String}}",
                            parameters={"t": tenant}).result_rows[0][0]

    assert (count("traces_mt"), count("security_events_mt"), count("alert_instances_mt")) == (2, 3, 1)
    with scoped(DataScope(services=("auth",))):
        assert (count("traces_mt"), count("security_events_mt"), count("alert_instances_mt")) == (1, 1, 0)
        spans = client.query("SELECT service_name FROM (SELECT * FROM traces_mt WHERE customer_id = {t:String}) "
                             "WHERE span_id IN (SELECT span_id FROM traces_mt)",
                             parameters={"t": tenant}).result_rows  # in subqueries too
        assert spans == [("auth",)]


def test_the_custom_role_store(client):
    from custom_roles import CustomRole, CustomRoleStore

    tenant = f"roles-live-{uuid.uuid4().hex[:8]}"
    store = CustomRoleStore(client)
    role = store.save(CustomRole(id="", tenant_id=tenant, name="Payments read", permissions=["dashboards:read:tenant"],
                                 services=["payments-*"]), "admin")
    plain = store.save(CustomRole(id="", tenant_id=tenant, name="Reports", permissions=["reports:read:tenant"]), "admin")
    assert [r.name for r in store.list(tenant)] == ["Payments read", "Reports"]
    assert store.get(tenant, plain.id).services is None and store.get(tenant, role.id).services == ["payments-*"]
    store.set_member(tenant, role.id, "u1", "admin", True)
    assert [r.id for r in store.roles_of(tenant, "u1")] == [role.id] and store.members(tenant, role.id) == ["u1"]
    store.set_member(tenant, role.id, "u1", "admin", False)
    assert store.roles_of(tenant, "u1") == [] and store.members(tenant, role.id) == []
    store.save(role, "admin", deleted=True)
    assert [r.name for r in store.list(tenant)] == ["Reports"]
