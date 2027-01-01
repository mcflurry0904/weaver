import { useEffect, useRef, useState } from "react";
import { Button, Spin } from "antd";
import { ReloadOutlined } from "@ant-design/icons";

export type StreamState = "connecting" | "live" | "reconnecting" | "offline";

export function LiveVideo({
  rackRoot,
  source,
  slotId,
  className,
  alt,
  testId,
  onFrame,
}: {
  rackRoot: string;
  source: "sentry" | "slot" | "hand";
  slotId?: string;
  className?: string;
  alt?: string;
  testId?: string;
  onFrame?: (info: { width: number; height: number; ts: number }) => void;
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const onFrameRef = useRef(onFrame);
  onFrameRef.current = onFrame;

  const [state, setState] = useState<StreamState>("connecting");
  const [reason, setReason] = useState("正在连接视频流…");
  const [hasFrame, setHasFrame] = useState(false);
  const [size, setSize] = useState({ width: 0, height: 0 });
  const [retryKey, setRetryKey] = useState(0);

  useEffect(() => {
    setState("connecting");
    setReason("正在连接视频流…");
    setHasFrame(false);
    const initialCanvas = canvasRef.current;
    if (initialCanvas) {
      const ctx = initialCanvas.getContext("2d");
      ctx?.clearRect(0, 0, initialCanvas.width, initialCanvas.height);
    }

    let disposed = false;
    let ws: WebSocket | null = null;
    let reconnectTimer: number | undefined;
    let watchdogTimer: number | undefined;
    let backoffMs = 500;
    let decoding = false;
    let pendingBlob: Blob | null = null;
    let sawFirstFrame = false;

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const params = new URLSearchParams({ source });
    if (slotId) params.set("slot_id", slotId);
    const url = `${proto}//${window.location.host}/api/v1${rackRoot}/video/ws?${params.toString()}`;

    const clearWatchdog = () => {
      if (watchdogTimer !== undefined) {
        window.clearTimeout(watchdogTimer);
        watchdogTimer = undefined;
      }
    };

    const armWatchdog = () => {
      clearWatchdog();
      watchdogTimer = window.setTimeout(() => {
        if (disposed) return;
        setState("reconnecting");
        setReason("视频流超时，正在重连…");
        ws?.close();
      }, 4500);
    };

    const scheduleReconnect = (msg: string, nextState: StreamState = "reconnecting") => {
      if (disposed) return;
      clearWatchdog();
      setState(nextState);
      setReason(msg);
      if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
      const delay = backoffMs;
      backoffMs = Math.min(backoffMs * 2, 3000);
      reconnectTimer = window.setTimeout(connect, delay);
    };

    const drawBlob = async (blob: Blob) => {
      pendingBlob = blob;
      if (decoding) return;
      decoding = true;
      try {
        while (pendingBlob && !disposed) {
          const current = pendingBlob;
          pendingBlob = null;
          let bitmap: ImageBitmap | undefined;
          try {
            bitmap = await createImageBitmap(current);
            if (disposed) return;
            const canvas = canvasRef.current;
            if (!canvas) return;
            if (canvas.width !== bitmap.width || canvas.height !== bitmap.height) {
              canvas.width = bitmap.width;
              canvas.height = bitmap.height;
              setSize({ width: bitmap.width, height: bitmap.height });
            }
            const ctx = canvas.getContext("2d");
            if (ctx) {
              ctx.drawImage(bitmap, 0, 0);
            }
            const now = Date.now();
            onFrameRef.current?.({ width: bitmap.width, height: bitmap.height, ts: now });
            if (!sawFirstFrame) {
              sawFirstFrame = true;
              setHasFrame(true);
            }
            backoffMs = 500;
            setState("live");
            armWatchdog();
          } catch {
            // 忽略单个损坏帧，等待下一帧。
          } finally {
            bitmap?.close();
          }
        }
      } finally {
        decoding = false;
      }
    };

    const connect = () => {
      if (disposed) return;
      if (reconnectTimer !== undefined) {
        window.clearTimeout(reconnectTimer);
        reconnectTimer = undefined;
      }
      try {
        ws = new WebSocket(url);
        ws.binaryType = "blob";
      } catch {
        scheduleReconnect("无法建立视频连接，正在重试…");
        return;
      }

      ws.onopen = () => {
        if (disposed) return;
        armWatchdog();
      };

      ws.onmessage = (event) => {
        if (disposed) return;
        if (typeof event.data === "string") {
          try {
            const msg = JSON.parse(event.data) as {
              type?: string;
              state?: StreamState;
              reason?: string;
            };
            if (msg.type === "status" && msg.state && msg.state !== "live") {
              setState(msg.state);
              if (msg.reason) setReason(msg.reason);
              armWatchdog();
            }
          } catch {
            // ignore malformed status frame
          }
          return;
        }
        if (event.data instanceof Blob) {
          void drawBlob(event.data);
        }
      };

      ws.onerror = () => {
        // onclose will handle reconnect
      };

      ws.onclose = () => {
        if (disposed) return;
        scheduleReconnect("视频流中断，正在重连…", "reconnecting");
      };
    };

    connect();

    return () => {
      disposed = true;
      clearWatchdog();
      if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
      pendingBlob = null;
      if (ws) {
        ws.onopen = null;
        ws.onmessage = null;
        ws.onerror = null;
        ws.onclose = null;
        ws.close();
      }
    };
  }, [rackRoot, source, slotId, retryKey]);

  const degraded = state !== "live";
  return (
    <div
      className={
        "livePlayer" +
        (degraded ? " degraded" : "") +
        (hasFrame ? " hasFrame" : "") +
        (className ? " " + className : "")
      }
      data-testid={testId}
      data-stream-state={state}
      data-frame-w={size.width}
      data-frame-h={size.height}
      aria-label={alt}
    >
      <canvas ref={canvasRef} />
      {degraded && (
        <div className="liveOverlay" role="status">
          {state !== "offline" && <Spin size="small" />}
          <span>{reason}</span>
          {(state === "reconnecting" || state === "offline") && (
            <Button
              size="small"
              type="text"
              icon={<ReloadOutlined />}
              onClick={() => setRetryKey((k) => k + 1)}
            >
              重试
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
