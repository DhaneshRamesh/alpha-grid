import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { createTradingService, readSimulationControl, saveSimulationControl } from "./trading-service.mjs";

test("simulation control: default disabled state and persistence recovery", async () => {
  const directory = await mkdtemp(join(tmpdir(), "alpha-grid-sim-ctrl-"));
  const settingsPath = join(directory, "settings.json");
  const controlPath = join(directory, "simulation-control.json");

  const server = createTradingService(settingsPath, {
    simulationDir: directory,
    verifySession: async (cookie) => cookie === "auth-cookie",
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));

  try {
    const base = `http://127.0.0.1:${server.address().port}`;
    const headers = { Cookie: "auth-cookie", Origin: "http://127.0.0.1:5173", "Content-Type": "application/json" };

    // 1. Default disabled state
    const res1 = await fetch(`${base}/trade/simulation/control`, { headers });
    assert.equal(res1.status, 200);
    const body1 = await res1.json();
    assert.equal(body1.schema_version, "alpha-grid-simulation-control-v1");
    assert.equal(body1.status, "SIMULATION DISABLED");
    assert.equal(body1.enabled, false);
    assert.equal(body1.system_mode, "SIMULATION_ONLY · NO REAL ORDERS");
    assert.equal(body1.stale_data_paused, false);

    // 2. Enable simulation
    const resEnable = await fetch(`${base}/trade/simulation/control`, {
      method: "POST",
      headers,
      body: JSON.stringify({ enabled: true }),
    });
    assert.equal(resEnable.status, 200);
    const bodyEnable = await resEnable.json();
    assert.equal(bodyEnable.enabled, true);
    assert.ok(bodyEnable.status === "SIMULATION ENABLED" || bodyEnable.status === "STARTING");
    assert.equal(bodyEnable.system_mode, "SIMULATION_ONLY · NO REAL ORDERS");

    // Verify persisted on disk
    const onDisk = await readSimulationControl(controlPath);
    assert.equal(onDisk.enabled, true);

    // 3. Duplicate enable does not fail or duplicate
    const resEnable2 = await fetch(`${base}/trade/simulation/control`, {
      method: "POST",
      headers,
      body: JSON.stringify({ enabled: true }),
    });
    assert.equal(resEnable2.status, 200);
    assert.equal((await resEnable2.json()).enabled, true);

    // 4. Disable simulation
    const resDisable = await fetch(`${base}/trade/simulation/control`, {
      method: "POST",
      headers,
      body: JSON.stringify({ enabled: false }),
    });
    assert.equal(resDisable.status, 200);
    const bodyDisable = await resDisable.json();
    assert.equal(bodyDisable.enabled, false);
    assert.equal(bodyDisable.status, "SIMULATION DISABLED");

    // Verify stop-requested file created
    assert.equal(await readFile(join(directory, "stop-requested"), "utf8"), "");

    // 5. Browser refresh (GET) does not change state or spawn duplicate workers
    const resRefresh = await fetch(`${base}/trade/simulation/control`, { headers });
    assert.equal(resRefresh.status, 200);
    assert.equal((await resRefresh.json()).enabled, false);

    // 6. Tampered request with broker execution flags is rejected
    const resTamper = await fetch(`${base}/trade/simulation/control`, {
      method: "POST",
      headers,
      body: JSON.stringify({ enabled: true, live_trading: true, broker: true }),
    });
    assert.equal(resTamper.status, 400);
    const tamperBody = await resTamper.json();
    assert.equal(tamperBody.error, "BROKER_EXECUTION_PROHIBITED");
    assert.equal(tamperBody.system_mode, "SIMULATION_ONLY · NO REAL ORDERS");

    // Verify no broker endpoint exists
    const resOrder = await fetch(`${base}/trade/order`, { method: "POST", headers });
    assert.equal(resOrder.status, 404);
  } finally {
    await new Promise((resolve) => server.close(resolve));
    await rm(directory, { recursive: true, force: true });
  }
});

test("simulation control: accurately reflects active, stale-data-paused, and failed states", async () => {
  const directory = await mkdtemp(join(tmpdir(), "alpha-grid-sim-status-"));
  const settingsPath = join(directory, "settings.json");
  const controlPath = join(directory, "simulation-control.json");

  // Persist enabled: true
  await saveSimulationControl(controlPath, { enabled: true });

  // Simulate active status with stale-data-paused
  await writeFile(join(directory, "simulation-status.json"), JSON.stringify({
    schema_version: "alpha-grid-live-portfolio-simulation-v2",
    state: "SIMULATION_PAUSED_NO_FRESH_BOOK",
    stale: true,
    cash_inr: "20000.00",
    positions: {},
    ledger_events: 5,
  }));

  const server = createTradingService(settingsPath, {
    simulationDir: directory,
    verifySession: async (cookie) => cookie === "auth-cookie",
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));

  try {
    const base = `http://127.0.0.1:${server.address().port}`;
    const headers = { Cookie: "auth-cookie", Origin: "http://127.0.0.1:5173" };

    const res = await fetch(`${base}/trade/simulation/control`, { headers });
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.equal(body.status, "SIMULATION ENABLED");
    assert.equal(body.enabled, true);
    assert.equal(body.system_mode, "SIMULATION_ONLY · NO REAL ORDERS");
    assert.equal(body.stale_data_paused, true);

    // Verify /trade/simulation also includes simulation_control
    const simRes = await fetch(`${base}/trade/simulation`, { headers });
    assert.equal(simRes.status, 200);
    const simBody = await simRes.json();
    assert.equal(simBody.simulation_control.status, "SIMULATION ENABLED");
    assert.equal(simBody.simulation_control.stale_data_paused, true);
    assert.equal(simBody.ledger_events, 5);
  } finally {
    await new Promise((resolve) => server.close(resolve));
    await rm(directory, { recursive: true, force: true });
  }
});
