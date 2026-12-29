import { ApiError } from "../api/client";

export function ErrorBox({ error, title = "Request failed" }: { error: unknown; title?: string }) {
  if (!error) return null;
  const e = error instanceof ApiError ? error : null;
  return (
    <div className="error-box" role="alert">
      <strong>{title}</strong>{" "}
      <code data-testid="error-code">{e ? e.code : "CLIENT_ERROR"}</code>
      <span className="error-message">: {e ? e.message : String(error)}</span>
      {e?.requestId && <div className="muted small">request id: {e.requestId}</div>}
      {e?.details && e.details.length > 0 && (
        <ul className="small">
          {e.details.slice(0, 10).map((d, i) => {
            const o = d as { loc?: unknown[]; msg?: string };
            return <li key={i}>{Array.isArray(o.loc) ? o.loc.join(".") + ": " : ""}{o.msg ?? JSON.stringify(d)}</li>;
          })}
        </ul>
      )}
    </div>
  );
}
