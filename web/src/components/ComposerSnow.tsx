import { useLayoutEffect, useRef, type CSSProperties, type ReactElement } from "react";
import "./ComposerSnow.css";

function seededRandom(seed: number) {
  return () => {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return seed / 4294967296;
  };
}

function snowGrains(count: number, seed: number) {
  const random = seededRandom(seed);
  return Array.from({ length: count }, (_, index) => {
    const y = random() ** 1.98;
    const shoulder = 1 - .16 * Math.max(0, 1 - Math.sqrt(1.85 * y));
    const x = (1 - random() ** 1.53) * shoulder;
    const distance = Math.min((1 - x) * 1.6, y);
    const edgeLight = Math.exp(-7 * distance);
    const opacity = x ** .82 * (1 - .56 * y)
      * (.48 + .44 * edgeLight) * (.40 + .60 * random());
    const size = .92 + 1.40 * random() ** 1.50;
    return <span className="composer-snow-grain" key={index} style={{
      "--grain-x": `${x * 100}%`, "--grain-y": `${y * 100}%`,
      "--grain-size": `${size}px`, "--grain-opacity": opacity,
    } as CSSProperties} />;
  });
}

function cornerGrains(count: number, seed: number) {
  const random = seededRandom(seed);
  return Array.from({ length: count }, (_, index) => {
    const angle = Math.PI / 2 * random() ** .86;
    const across = Math.cos(angle);
    const down = Math.sin(angle);
    const inset = .65 + 9.5 * random() ** 2.25;
    const size = .50 + 1.15 * random() ** 1.7;
    const opacity = (.17 + .56 * Math.exp(-inset / 4.6)) * (.34 + .66 * random());
    return <span className="composer-snow-corner-grain" key={index} style={{
      right: `calc(var(--snow-corner-radius) * ${1 - across} + ${inset * across}px)`,
      top: `calc(var(--snow-corner-radius) * ${1 - down} + ${inset * down}px)`,
      width: size, height: size, opacity,
    }} />;
  });
}

type IcePoint = { x: number; y: number };
type CrystalRoot = [edgePosition: number, inset: number, heading: number, reach: number, opacity: number];
type RimCrystal = [right: number, top: number, radius: number, opacity: number];

function iceCrystals(roots: CrystalRoot[], seed: number, strokeScale = 1) {
  const random = seededRandom(seed);
  return roots.map(([edgePosition, inset, heading, reach, opacity], index) => {
    const strokes: ReactElement[] = [];
    const stroke = (from: IcePoint, angle: number, length: number, weight: number, alpha: number) => {
      strokes.push(<span className="composer-snow-ice-stroke" key={strokes.length} style={{
        left: from.x, top: from.y, width: length, height: weight * strokeScale, opacity: alpha,
        "--ice-angle": `${angle}deg`,
      } as CSSProperties} />);
      const radians = angle * Math.PI / 180;
      return { x: from.x + length * Math.cos(radians), y: from.y + length * Math.sin(radians) };
    };

    // Each crystal grows from a rim point, with uneven offshoots along its stem.
    const first = .26 + random() * .22;
    const second = .24 + random() * .10;
    let tip = { x: 0, y: 0 };
    let direction = heading;
    let side = random() < .5 ? -1 : 1;
    for (const [step, share] of [first, second, 1 - first - second].entries()) {
      const light = opacity * (1 - step * .23);
      tip = stroke(tip, direction, reach * share, .66 - step * .11, light);
      if (step < 2) {
        const branchAngle = direction + side * (22 + random() * 44);
        const branchLength = reach * (.18 + random() * .24);
        const branch = stroke(tip, branchAngle, branchLength * .64, .47, light * .69);
        stroke(branch, branchAngle + side * (7 + random() * 19), branchLength * .36, .40, light * .49);
        stroke(branch, branchAngle - side * (31 + random() * 36), branchLength * .46, .36, light * .45);
      }
      direction += (random() - .5) * 37;
      side = -side;
    }
    return <span className="composer-snow-crystal" key={index} style={{ left: `${edgePosition}%`, top: inset }}>
      {strokes}
    </span>;
  });
}

const upperGrains = snowGrains(446, 7311);
const lowerGrains = snowGrains(153, 3497);
const upperCornerGrains = cornerGrains(136, 6193);
const lowerCornerGrains = cornerGrains(84, 4873);
const upperCrystals = iceCrystals([
  [9, 1, 164, 26, .18], [25, 1, 151, 22, .23],
  [41, 1, 155, 26, .30], [53, 0, 138, 20, .34], [63, 1, 153, 25, .41],
  [70, 0, 115, 16, .48], [76, 1, 146, 24, .53], [82, 0, 125, 23, .62],
  [87, 2, 149, 27, .64], [92, 4, 119, 21, .73], [96, 8, 143, 23, .76],
  [99, 15, 150, 17, .72], [100, 21, 161, 12, .57], [100, 28, 169, 9, .43],
], 8153);
const lowerCrystals = iceCrystals([
  [52, 1, 150, 17, .30], [68, 1, 122, 13, .39], [80, 3, 150, 19, .51],
  [91, 6, 137, 14, .59], [98, 14, 158, 15, .63], [100, 25, 165, 14, .56],
], 7342);
const upperFineCrystals = iceCrystals([
  [44, 1, 142, 17, .33], [58, 1, 159, 22, .40], [68, 2, 129, 14, .51],
  [73, 1, 159, 23, .46], [79, 2, 136, 17, .56], [84, 2, 124, 11, .63],
  [89, 2, 148, 18, .58], [92, 3, 114, 12, .69], [96, 9, 156, 13, .64],
], 6357, .75);
const lowerFineCrystals = iceCrystals([
  [58, 1, 143, 12, .39], [75, 1, 124, 12, .46],
  [88, 3, 137, 11, .55], [95, 7, 148, 12, .59],
], 4179, .73);

function rimCrystals(points: RimCrystal[], seed: number) {
  const random = seededRandom(seed);
  return points.map(([right, top, radius, opacity], index) => {
    const turn = random() * 62;
    return <span className="composer-snow-rim-crystal" key={index} style={{ right, top, opacity }}>
      {[9, 76, 144, 189, 249, 310].filter((_, arm) => arm !== index % 6).map(bearing => <span
        className="composer-snow-ice-stroke"
        key={bearing}
        style={{
          left: 0, top: 0, width: radius * (.42 + .58 * random()),
          height: .44 + .22 * random(),
          "--ice-angle": `${bearing + turn + (random() - .5) * 23}deg`,
        } as CSSProperties}
      />)}
    </span>;
  });
}

const upperRimCrystals = rimCrystals([
  [4, 17, 2.9, .58], [8, 12, 2.2, .66], [16, 6, 2.8, .58],
  [27, 8, 2.5, .61], [53, 6, 1.7, .45],
], 2961);
const lowerRimCrystals = rimCrystals([
  [4, 19, 2.5, .53], [9, 12, 2.6, .59], [18, 6, 2.1, .62], [34, 5, 1.7, .48],
], 3389);
const flakeCount = 48;
const random = seededRandom(2247);
const fallingSnow = Array.from({ length: flakeCount }, (_, index) => {
  const depth = random() ** 1.65;
  const duration = 14.5 - depth * 7;
  return <span className="composer-snow-dot" key={index} style={{
    "--flake-x": `${(index + random()) * 100 / flakeCount}%`,
    "--flake-size": `${.94 + 2.86 * depth ** 1.38}px`,
    "--flake-core": `${86 - depth * 38}%`,
    "--flake-opacity": .34 + .48 * depth ** .85,
    "--flake-duration": `${duration}s`, "--flake-delay": `${-random() * duration}s`,
    "--flake-drift": `${(random() - .5) * (8 + depth * 7)}px`,
  } as CSSProperties} />;
});

export default function ComposerSnow() {
  const ref = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const snow = ref.current;
    const composer = snow?.parentElement;
    if (!snow || !composer) return;
    const radius = getComputedStyle(composer).borderTopRightRadius;
    if (/^\d+(\.\d+)?px$/.test(radius)) snow.style.setProperty("--snow-corner-radius", radius);
    const resize = () => { snow.dataset.compact = String(composer.offsetHeight < 72); };
    const observer = typeof ResizeObserver === "undefined" ? undefined : new ResizeObserver(resize);
    resize();
    observer?.observe(composer);
    let typing: ReturnType<typeof setTimeout> | undefined;
    const onInput = () => {
      snow.dataset.typing = "true";
      clearTimeout(typing);
      typing = setTimeout(() => { delete snow.dataset.typing; }, 920);
    };
    composer.addEventListener("input", onInput);
    return () => {
      observer?.disconnect();
      composer.removeEventListener("input", onInput);
      clearTimeout(typing);
    };
  }, []);

  return <div className="composer-snow" ref={ref} aria-hidden="true">
    <div className="composer-snow-field">{fallingSnow}</div>
    <div className="composer-snow-frost">
      <div className="composer-snow-pattern upper">
        {upperGrains}{upperFineCrystals}{upperCrystals}{upperCornerGrains}{upperRimCrystals}
      </div>
      <div className="composer-snow-pattern lower">
        {lowerGrains}{lowerFineCrystals}{lowerCrystals}{lowerCornerGrains}{lowerRimCrystals}
      </div>
    </div>
    <div className="composer-snow-cap" />
  </div>;
}
