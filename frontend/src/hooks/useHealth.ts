import { useCallback, useEffect, useState } from "react";
import { api } from "../api/endpoints";

export function useHealth(pollIntervalMs: number = 30000) {
  const [isHealthy, setIsHealthy] = useState<boolean | null>(null);
  const [healthChecking, setHealthChecking] = useState<boolean>(true);

  const checkHealth = useCallback(async () => {
    setHealthChecking(true);
    try {
      const res = await api.getHealth(true);
      const statusOk = res.status === "ok" || res.status === "healthy";
      const dbOk = res.database === undefined || res.database === "connected";
      setIsHealthy(statusOk && dbOk);
    } catch {
      setIsHealthy(false);
    } finally {
      setHealthChecking(false);
    }
  }, []);

  useEffect(() => {
    checkHealth();
    if (pollIntervalMs > 0) {
      const interval = setInterval(checkHealth, pollIntervalMs);
      return () => clearInterval(interval);
    }
  }, [checkHealth, pollIntervalMs]);

  return { isHealthy, healthChecking, checkHealth };
}
