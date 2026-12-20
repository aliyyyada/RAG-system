"""Validate the resolved Compose model without printing secrets."""

import json
import sys

model = json.load(sys.stdin)
services = model["services"]
assert set(services) == {"app", "worker", "proxy", "migrate"}
assert services["migrate"]["profiles"] == ["maintenance"]
assert model["networks"]["services"]["external"]
assert all(v["external"] for v in model["volumes"].values())
for key, service in services.items():
    assert "build" not in service and service["pull_policy"] == "never"
    expected = "proxy" if key == "proxy" else "backend"
    assert service["image"] == f"rag/{expected}:{sys.argv[1]}"
    if key != "proxy":
        env = service["environment"]
        assert "@epoz-postgres:5432/" in env["DATABASE_URL"]
        assert env["OLLAMA_URL"] == "http://epoz-ollama:11434"
        assert "services" in service["networks"]
assert (
    "default" in services["proxy"]["networks"]
    and "default" in services["app"]["networks"]
)
assert not services["worker"]["environment"]["EPOZ_INTEGRATION_TOKEN"]
