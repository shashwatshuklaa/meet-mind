export interface LivenessPayload {
  status: "ok";
  service: string;
  environment: string;
}

export interface ReadinessPayload {
  status: "ready" | "unavailable";
  database: "ok" | "unavailable";
  pgvector_enabled: boolean;
}

export interface SystemHealthResult {
  apiReachable: boolean;
  environment: string | null;
  database: "ok" | "unavailable" | "unknown";
  pgvectorEnabled: boolean;
}

const DEFAULT_API_BASE_URL = "http://127.0.0.1:8000";

export function getApiBaseUrl(): string {
  const configured = import.meta.env.VITE_API_BASE_URL?.trim();
  if (!configured) {
    return DEFAULT_API_BASE_URL;
  }
  return configured.replace(/\/+$/, "");
}

export async function fetchSystemHealth(
  signal?: AbortSignal,
): Promise<SystemHealthResult> {
  const baseUrl = getApiBaseUrl();

  try {
    const liveResponse = await fetch(`${baseUrl}/api/v1/health/live`, {
      signal,
      headers: { Accept: "application/json" },
    });
    if (!liveResponse.ok) {
      return {
        apiReachable: false,
        environment: null,
        database: "unknown",
        pgvectorEnabled: false,
      };
    }

    const live = (await liveResponse.json()) as LivenessPayload;

    try {
      const readyResponse = await fetch(`${baseUrl}/api/v1/health/ready`, {
        signal,
        headers: { Accept: "application/json" },
      });
      const ready = (await readyResponse.json()) as ReadinessPayload;
      return {
        apiReachable: true,
        environment: live.environment,
        database: readyResponse.ok && ready.database === "ok" ? "ok" : "unavailable",
        pgvectorEnabled: Boolean(ready.pgvector_enabled),
      };
    } catch {
      return {
        apiReachable: true,
        environment: live.environment,
        database: "unavailable",
        pgvectorEnabled: false,
      };
    }
  } catch {
    return {
      apiReachable: false,
      environment: null,
      database: "unknown",
      pgvectorEnabled: false,
    };
  }
}
