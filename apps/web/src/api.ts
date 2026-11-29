import { useCallback, useEffect, useRef, useState } from "react";

let csrf: string | null = null;
let authenticationVersion = 0;
export function setCsrf(value: string | null): void {
  if (csrf !== value) authenticationVersion += 1;
  csrf = value;
}
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId?: string;
  constructor(
    message: string,
    status: number,
    code: string,
    requestId?: string,
  ) {
    super(message);
    this.status = status;
    this.code = code;
    this.requestId = requestId;
  }
}
export async function request<T>(
  path: string,
  method = "GET",
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  if (import.meta.env.VITE_PUBLIC_DEMO === "true") {
    const { demoRequest } = await import("./demo/api");
    return demoRequest<T>(path, method, signal);
  }
  const headers: Record<string, string> = { Accept: "application/json" };
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    headers["Idempotency-Key"] = crypto.randomUUID();
    if (csrf) headers["X-CSRF-Token"] = csrf;
  }
  const requestAuthenticationVersion = authenticationVersion;
  const response = await fetch(path, {
    method,
    headers,
    credentials: "same-origin",
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  });
  if (response.status === 204) return undefined as T;
  let data;
  try {
    data = await response.json();
  } catch (error) {
    if (signal?.aborted) throw error;
    if (response.ok) {
      throw new ApiError(
        "The server returned an invalid JSON response. Please try again.",
        response.status,
        "invalid_response",
      );
    }
  }
  if (!response.ok) {
    const publicAuthentication = [
      "/api/auth/session",
      "/api/auth/login",
      "/api/auth/register",
      "/api/auth/recover",
    ].includes(path);
    const invalidPasswordProof =
      path === "/api/auth/password" &&
      ["invalid_credentials", "invalid_password"].includes(data?.error?.code);
    if (
      response.status === 401 &&
      !signal?.aborted &&
      requestAuthenticationVersion === authenticationVersion &&
      !publicAuthentication &&
      !invalidPasswordProof &&
      typeof window !== "undefined"
    ) {
      window.dispatchEvent(new Event("arcloom:session-expired"));
    }
    throw new ApiError(
      data?.error?.message ?? `Request failed (${response.status})`,
      response.status,
      data?.error?.code ?? "http_error",
      data?.request_id,
    );
  }
  return data as T;
}
export function errorText(error: unknown): string {
  return error instanceof ApiError
    ? `${error.message}${error.requestId ? ` · Request ${error.requestId}` : ""}`
    : error instanceof Error
      ? error.message
      : "An unexpected error occurred.";
}

type RemoteRetry = {
  delays: readonly number[];
  shouldRetry: (error: unknown) => boolean;
};

function retryDelay(ms: number, signal: AbortSignal): Promise<void> {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const cancel = () => {
      window.clearTimeout(timer);
      reject(signal.reason);
    };
    const timer = window.setTimeout(() => {
      signal.removeEventListener("abort", cancel);
      resolve();
    }, ms);
    signal.addEventListener("abort", cancel, { once: true });
  });
}

async function readRemote<T>(
  path: string,
  signal: AbortSignal,
  retry?: RemoteRetry,
): Promise<T> {
  for (let attempt = 0; ; attempt += 1) {
    signal.throwIfAborted();
    try {
      return await request<T>(path, "GET", undefined, signal);
    } catch (error) {
      const delay = retry?.delays[attempt];
      if (delay === undefined || !retry?.shouldRetry(error)) throw error;
      await retryDelay(delay, signal);
    }
  }
}

export function useRemote<T>(
  path: string | null,
  revision: number,
  interval = 0,
  retry?: RemoteRetry,
) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const sequence = useRef(0);
  const pending = useRef<AbortController | null>(null);
  const previousPath = useRef(path);
  const previousRevision = useRef(revision);
  const refresh = useCallback(
    async (signal?: AbortSignal) => {
      if (retry && pending.current) return;
      const id = ++sequence.current;
      pending.current?.abort();
      pending.current = null;
      if (!path) {
        setData(null);
        setError(null);
        setLoading(false);
        return;
      }
      const abort = new AbortController();
      pending.current = abort;
      if (retry) setLoading(true);
      const cancel = () => abort.abort();
      if (signal?.aborted) cancel();
      else signal?.addEventListener("abort", cancel, { once: true });
      try {
        const value = await readRemote<T>(path, abort.signal, retry);
        if (id === sequence.current && !abort.signal.aborted) {
          setData(value);
          setError(null);
        }
      } catch (e) {
        if (!abort.signal.aborted && id === sequence.current)
          setError(errorText(e));
      } finally {
        signal?.removeEventListener("abort", cancel);
        if (pending.current === abort) pending.current = null;
        if (id === sequence.current && !abort.signal.aborted) setLoading(false);
      }
    },
    [path, retry],
  );
  useEffect(() => {
    const abort = new AbortController();
    setLoading(true);
    if (
      previousPath.current !== path ||
      (retry && previousRevision.current !== revision)
    )
      setData(null);
    previousPath.current = path;
    previousRevision.current = revision;
    setError(null);
    void refresh(abort.signal);
    const timer = interval
      ? window.setInterval(() => {
          if (!document.hidden && !pending.current) void refresh(abort.signal);
        }, interval)
      : undefined;
    return () => {
      sequence.current += 1;
      abort.abort();
      pending.current?.abort();
      pending.current = null;
      if (timer) window.clearInterval(timer);
    };
  }, [path, refresh, revision, interval, retry]);
  const switching =
    previousPath.current !== path || previousRevision.current !== revision;
  return {
    data: retry && switching ? null : data,
    error: retry && switching ? null : error,
    loading: loading || Boolean(retry && switching),
    refresh,
  };
}
