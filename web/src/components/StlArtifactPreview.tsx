import { useEffect, useRef, useState } from "react";
import {
  DirectionalLight,
  DoubleSide,
  HemisphereLight,
  Mesh,
  MeshStandardMaterial,
  PerspectiveCamera,
  Scene,
  Vector3,
  WebGLRenderer,
} from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { STLLoader } from "three/addons/loaders/STLLoader.js";
import "./StlArtifactPreview.css";

// Bound the browser's source buffer independently of the authenticated download.
// At 500k faces, positions and normals alone consume about 34 MiB before upload.
const MAX_SOURCE_BYTES = 32 * 1024 * 1024;
const MAX_TRIANGLES = 500_000;
class MeshTooLarge extends Error {}

async function readSource(src: string, size: number, signal: AbortSignal) {
  const response = await fetch(src, { signal });
  if (!response.ok || !response.body) throw new Error("STL read failed");
  const bytes = new Uint8Array(size);
  const reader = response.body.getReader();
  let offset = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (offset + value.length > bytes.length) throw new Error("STL size changed");
      bytes.set(value, offset);
      offset += value.length;
    }
    if (offset !== size) throw new Error("STL read incomplete");
    return bytes;
  } catch (error) {
    await reader.cancel().catch(() => {});
    throw error;
  } finally {
    reader.releaseLock();
  }
}

function readGeometry(bytes: Uint8Array<ArrayBuffer>) {
  const triangles = bytes.length >= 84 ? new DataView(bytes.buffer).getUint32(80, true) : 0;
  let input = bytes.buffer;
  // STLLoader can infer binary from a header. Check its length before letting
  // the declared triangle count allocate buffers.
  if (triangles && bytes.length === 84 + 50 * triangles) {
    if (triangles > MAX_TRIANGLES) throw new MeshTooLarge();
  } else {
    const source = new TextDecoder("utf-8", { fatal: true }).decode(bytes).trimStart();
    if (!source.startsWith("solid") || source.includes("\0")) throw new Error("Invalid STL header");
    let facets = 0;
    for (const _ of source.matchAll(/(?:^|\s)facet(?=\s)/g)) {
      if (++facets > MAX_TRIANGLES) throw new MeshTooLarge();
    }
    input = new TextEncoder().encode(source).buffer;
  }
  const geometry = new STLLoader().parse(input);
  const positions = geometry.getAttribute("position");
  if (positions && positions.count > MAX_TRIANGLES * 3) {
    geometry.dispose();
    throw new MeshTooLarge();
  }
  geometry.computeBoundingBox();
  const bounds = geometry.boundingBox;
  const radius = bounds ? bounds.getSize(new Vector3()).length() / 2 : 0;
  if (!positions?.count || positions.count % 3 || !Number.isFinite(radius) || radius <= 0 || !bounds) {
    geometry.dispose();
    throw new Error("Invalid STL geometry");
  }
  const center = bounds.getCenter(new Vector3());
  geometry.translate(-center.x, -center.y, -center.z);
  geometry.scale(1 / radius, 1 / radius, 1 / radius);
  geometry.computeVertexNormals();
  return geometry;
}

type Status = "loading" | "ready" | "invalid" | "webgl" | "too-large" | "read-error";

function mountModel(surface: HTMLDivElement, geometry: ReturnType<typeof readGeometry>,
  setStatus: (status: Status) => void) {
  let renderer;
  try {
    renderer = new WebGLRenderer({ alpha: true, antialias: true });
  } catch {
    geometry.dispose();
    setStatus("webgl");
    return;
  }

  const canvas = renderer.domElement;
  canvas.setAttribute("aria-label", "STL 模型");
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  surface.append(canvas);
  const scene = new Scene();
  const material = new MeshStandardMaterial({ color: 0x80aee1, roughness: 0.82, side: DoubleSide });
  scene.add(new Mesh(geometry, material));
  const keyLight = new DirectionalLight(0xffffff, 2.5);
  keyLight.position.set(3, -4, 5);
  scene.add(keyLight, new HemisphereLight(0xe8f4ff, 0x53627a, 2));

  const camera = new PerspectiveCamera(42, 1, 0.02, 200);
  const direction = new Vector3(1, -1.5, 1).normalize();
  camera.up.set(0, 0, 1);
  camera.position.copy(direction).multiplyScalar(4);
  const controls = new OrbitControls(camera, canvas);
  controls.minDistance = 0.35;
  const render = () => renderer.render(scene, camera);
  controls.addEventListener("change", render);
  let fitted = false;
  const fit = () => {
    const halfY = camera.fov * Math.PI / 360;
    const halfX = Math.atan(Math.tan(halfY) * camera.aspect);
    const distance = 1.16 / Math.sin(Math.min(halfX, halfY));
    controls.maxDistance = Math.max(35, distance * 2);
    controls.target.set(0, 0, 0);
    camera.position.copy(direction).multiplyScalar(distance);
    controls.update();
    render();
  };
  const resize = () => {
    const { clientWidth: width, clientHeight: height } = surface;
    if (!width || !height) return;
    renderer.setSize(width, height, false);
    camera.aspect = width / height;
    camera.updateProjectionMatrix();
    if (fitted) {
      render();
    } else {
      fitted = true;
      fit();
      setStatus("ready");
    }
  };
  const contextLost = () => setStatus("webgl");
  const contextRestored = () => {
    resize();
    if (fitted) setStatus("ready");
  };
  canvas.addEventListener("webglcontextlost", contextLost);
  canvas.addEventListener("webglcontextrestored", contextRestored);
  const resizeObserver = new ResizeObserver(resize);
  resizeObserver.observe(surface);
  resize();

  return { fit, dispose() {
    resizeObserver.disconnect();
    canvas.removeEventListener("webglcontextlost", contextLost);
    canvas.removeEventListener("webglcontextrestored", contextRestored);
    controls.removeEventListener("change", render);
    controls.dispose();
    material.dispose();
    geometry.dispose();
    renderer.dispose();
    renderer.forceContextLoss();
    canvas.remove();
  } };
}

const ERRORS = {
  invalid: "STL 模型为空或格式无效。",
  webgl: "当前浏览器无法启动三维预览，可下载原文件查看。",
  "too-large": "模型超过三维预览预算，可下载原文件查看。",
  "read-error": "未能完整读取 STL，请重新打开文件或下载原件。",
};

export default function StlArtifactPreview({ src, size, title }: { src?: string; size?: number; title: string }) {
  const viewport = useRef<HTMLDivElement>(null);
  const model = useRef<ReturnType<typeof mountModel>>(undefined);
  const [status, setStatus] = useState<Status>("loading");

  useEffect(() => {
    const surface = viewport.current;
    if (!surface || !src || !size) {
      setStatus("invalid");
      return;
    }
    if (size > MAX_SOURCE_BYTES) {
      setStatus("too-large");
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    setStatus("loading");
    readSource(src, size, signal).then((bytes) => {
      if (signal.aborted) return;
      try {
        model.current = mountModel(surface, readGeometry(bytes), setStatus);
      } catch (error) {
        setStatus(error instanceof MeshTooLarge ? "too-large" : "invalid");
      }
    }, () => {
      if (!signal.aborted) setStatus("read-error");
    });
    return () => {
      controller.abort();
      model.current?.dispose();
      model.current = undefined;
    };
  }, [src, size]);

  return <section className="stl-artifact-preview" aria-label={title + " 三维预览"}>
    <div className="stl-artifact-viewport" ref={viewport} />
    {status === "ready" && <button type="button" className="stl-fit-view"
      onClick={() => model.current?.fit()}>适应视图</button>}
    {status === "loading" && <p className="diff-empty stl-preview-status" role="status">正在加载三维模型…</p>}
    {status in ERRORS && <p className="preview-error stl-preview-status"
      role="alert">{ERRORS[status as keyof typeof ERRORS]}</p>}
  </section>;
}
