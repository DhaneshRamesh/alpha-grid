import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { AutomationSettings, TradeDesk } from "./TradingWorkspace";
import SimulationWorkspace from "./SimulationWorkspace";

describe("Simulation Control UI", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("renders default disabled state and toggles to enabled with safety badge in Trading settings", async () => {
    let enabledState = false;

    global.fetch = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/trade/settings") {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ settings: null }),
        });
      }
      if (url === "/trade/simulation/control") {
        if (init?.method === "POST") {
          const body = JSON.parse(init.body as string);
          enabledState = Boolean(body.enabled);
          return Promise.resolve({
            ok: true,
            json: () =>
              Promise.resolve({
                schema_version: "alpha-grid-simulation-control-v1",
                status: enabledState ? "SIMULATION ENABLED" : "SIMULATION DISABLED",
                enabled: enabledState,
                system_mode: "SIMULATION_ONLY · NO REAL ORDERS",
                stale_data_paused: false,
              }),
          });
        }
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              schema_version: "alpha-grid-simulation-control-v1",
              status: enabledState ? "SIMULATION ENABLED" : "SIMULATION DISABLED",
              enabled: enabledState,
              system_mode: "SIMULATION_ONLY · NO REAL ORDERS",
              stale_data_paused: false,
            }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    }) as any;

    render(<AutomationSettings />);

    // Always displays safety badge
    expect(await screen.findByText("SIMULATION_ONLY · NO REAL ORDERS")).toBeTruthy();

    // Default disabled state
    expect(await screen.findByText("SIMULATION DISABLED")).toBeTruthy();
    const btn = screen.getByRole("button", { name: "Enable Simulation" });
    expect(btn).toBeTruthy();

    // Toggle to enable
    fireEvent.click(btn);

    await waitFor(() => {
      expect(screen.getByText("SIMULATION ENABLED")).toBeTruthy();
      expect(screen.getByRole("button", { name: "Disable Simulation" })).toBeTruthy();
    });
  });

  it("displays safety badge and status in Trade desk", async () => {
    global.fetch = vi.fn().mockImplementation((url: string) => {
      if (url === "/trade/simulation/control") {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              schema_version: "alpha-grid-simulation-control-v1",
              status: "SIMULATION ENABLED",
              enabled: true,
              system_mode: "SIMULATION_ONLY · NO REAL ORDERS",
              stale_data_paused: true,
            }),
        });
      }
      if (url === "/trade/status") {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ execution: "UNAVAILABLE", reason: "Offline" }),
        });
      }
      if (url === "/trade/settings") {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ settings: null }) });
      }
      if (url === "/trade/account") {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ status: "CACHE_ONLY", panels: {} }) });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    }) as any;

    render(
      <TradeDesk
        onSettings={() => {}}
        engineSnapshot={null}
        engineConnection="CLOSED"
        historical={null}
      />
    );

    expect(await screen.findByText("SIMULATION_ONLY · NO REAL ORDERS")).toBeTruthy();
    expect(await screen.findByText("SIMULATION ENABLED")).toBeTruthy();
    expect(await screen.findByText("(stale-data-paused)")).toBeTruthy();
  });

  it("displays safety badge, starting, failed, and toggle button in Simulator", async () => {
    let enabledState = false;

    global.fetch = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/trade/simulation/control" && init?.method === "POST") {
        const body = JSON.parse(init.body as string);
        enabledState = Boolean(body.enabled);
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              schema_version: "alpha-grid-simulation-control-v1",
              status: enabledState ? "SIMULATION ENABLED" : "SIMULATION DISABLED",
              enabled: enabledState,
              system_mode: "SIMULATION_ONLY · NO REAL ORDERS",
              stale_data_paused: false,
            }),
        });
      }
      if (url === "/trade/simulation") {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              schema_version: "alpha-grid-live-portfolio-simulation-v2",
              state: "OBSERVING",
              cash_inr: "20000.00",
              trades: [],
              positions: [],
              decisions: [],
              opportunity_radar: [],
              simulation_control: {
                status: "STARTING",
                enabled: true,
                system_mode: "SIMULATION_ONLY · NO REAL ORDERS",
                stale_data_paused: false,
              },
            }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    }) as any;

    render(<SimulationWorkspace historical={null} />);

    expect(await screen.findByText("SIMULATION_ONLY · NO REAL ORDERS")).toBeTruthy();
    expect(await screen.findByText("STARTING")).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Disable Simulation" })).toBeTruthy();
  });
});
