import { useEffect, useRef } from "react";
import type { DshApiClient } from "./dsh-api";
import { uuid } from "./util";
import type { DshItem } from "./protocol";

// Older wrappers return localized errors for failures before the stream opens.
export function retryWatch(error?: string) {
  return !!error && /^(连接|订阅已结束|无法连接本机 DSH|无法建立 DSH 实时连接|DSH (连接已|订阅过多|订阅数量已达上限|实时连接中断|实时显示暂时积压|原生数据读取失败)|读取 DSH 数据超时)/.test(error);
}

// Keep a single private lease while the view is mounted. Never retry controls.
export function useDshWatch(api: DshApiClient, sid: string, request: Record<string, unknown> | null,
  receive: (rows: DshItem[]) => void, ended?: (error?: string) => void) {
  const callbacks = useRef({ receive, ended });
  callbacks.current = { receive, ended };
  const query = request && JSON.stringify(request);
  useEffect(() => {
    if (!query || !api.observe) return;
    let active = true, retry: ReturnType<typeof setTimeout>, unsubscribe: (() => void) | undefined;
    const scopedQuery = JSON.stringify({ ...JSON.parse(query), slot: uuid() });
    let delay = 2500;
    const start = () => {
      unsubscribe = api.observe?.(sid, scopedQuery, frame => {
        delay = 2500;
        if (active) callbacks.current.receive(frame.items);
      }, error => {
        if (!active) return;
        callbacks.current.ended?.(error);
        if (retryWatch(error)) {
          retry = setTimeout(start, delay);
          delay = Math.min(15000, delay * 2);
        }
      });
    };
    start();
    return () => { active = false; clearTimeout(retry); unsubscribe?.(); };
  }, [api, sid, query]);
}
