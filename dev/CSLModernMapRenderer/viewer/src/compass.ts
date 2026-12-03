import type {IControl, Map as MapLibreMap} from 'maplibre-gl';
import {i18n} from './i18n';
import './compass.css';

const SVG_NS = 'http://www.w3.org/2000/svg';
const normalize = (value: number): number => ((value % 360) + 360) % 360;

/**
 * 指南针：显示当前地图朝向，拖动可自由旋转，单击回到「输出朝向」。
 *
 * 预览默认与位图导出的旋转角绑定（`dragRotate` 关闭）。这里引入一个相对输出朝向的
 * 自由偏移 `offset`：所有取景调用都通过 `outputBearing()` 把它加上，用户转过的朝向
 * 不会被 fitBounds / easeTo 拧回去；宿主下发新的输出角度时由 `applyOutputRotation` 清零。
 */
export class CompassControl implements IControl {
  private map!: MapLibreMap;
  private readonly root = document.createElement('div');
  private readonly button = document.createElement('button');
  private readonly rose = document.createElementNS(SVG_NS, 'g');
  private readonly abort = new AbortController();
  private drag: {id: number; angle: number; bearing: number; moved: boolean} | null = null;
  private offsetValue = 0;

  constructor(
    /** 不含自由偏移的输出朝向（MapLibre bearing）。 */
    private readonly baseBearing: () => number,
    private readonly interacted: () => void) {}

  /** 用户自由旋转相对输出朝向的偏移（度，0～360）。 */
  get offset(): number { return this.offsetValue; }

  onAdd(map: MapLibreMap): HTMLElement {
    this.map = map;
    this.root.className = 'maplibregl-ctrl maplibregl-ctrl-group map-compass';
    this.button.type = 'button';
    this.button.className = 'map-compass-button';
    this.button.setAttribute('aria-label', i18n.t('compass_reset'));
    this.button.title = i18n.t('compass_reset');
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('viewBox', '0 0 40 40');
    svg.setAttribute('width', '30'); svg.setAttribute('height', '30');
    svg.setAttribute('aria-hidden', 'true');
    const ring = document.createElementNS(SVG_NS, 'circle');
    ring.setAttribute('cx', '20'); ring.setAttribute('cy', '20'); ring.setAttribute('r', '17');
    ring.setAttribute('class', 'map-compass-ring');
    const ticks = document.createElementNS(SVG_NS, 'path');
    ticks.setAttribute('class', 'map-compass-ticks');
    ticks.setAttribute('d', 'M20 4v3M20 33v3M4 20h3M33 20h3');
    const needleNorth = document.createElementNS(SVG_NS, 'path');
    needleNorth.setAttribute('class', 'map-compass-north');
    needleNorth.setAttribute('d', 'M20 7l4.2 13H15.8z');
    const needleSouth = document.createElementNS(SVG_NS, 'path');
    needleSouth.setAttribute('class', 'map-compass-south');
    needleSouth.setAttribute('d', 'M20 33l4.2-13H15.8z');
    const label = document.createElementNS(SVG_NS, 'text');
    label.setAttribute('class', 'map-compass-label');
    label.setAttribute('x', '20'); label.setAttribute('y', '5.5'); label.setAttribute('text-anchor', 'middle');
    label.textContent = 'N';
    this.rose.append(needleNorth, needleSouth, label);
    svg.append(ring, ticks, this.rose);
    this.button.append(svg);
    this.root.append(this.button);

    const options = {signal: this.abort.signal};
    this.button.addEventListener('pointerdown', event => {
      if (event.button !== 0) return;
      event.preventDefault();
      this.map.stop();
      this.drag = {id: event.pointerId, angle: this.pointerAngle(event), bearing: this.map.getBearing(), moved: false};
      this.button.setPointerCapture(event.pointerId);
    }, options);
    this.button.addEventListener('pointermove', event => {
      if (!this.drag || this.drag.id !== event.pointerId) return;
      const angle = this.pointerAngle(event);
      const delta = angle - this.drag.angle;
      if (!this.drag.moved && Math.abs(delta) < 1.5) return;
      this.drag.moved = true;
      // 指针顺时针 dragging δ：北针顺时针转动 δ，等价于 bearing 减 δ。
      this.map.setBearing(this.drag.bearing - delta);
      this.interacted();
    }, options);
    const end = (event: PointerEvent) => {
      if (!this.drag || this.drag.id !== event.pointerId) return;
      const moved = this.drag.moved;
      this.drag = null;
      if (!moved) this.reset();
    };
    this.button.addEventListener('pointerup', end, options);
    this.button.addEventListener('pointercancel', event => { if (this.drag?.id === event.pointerId) this.drag = null; }, options);
    this.button.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); this.reset(); }
    }, options);
    this.map.on('rotate', () => this.update());
    this.update();
    return this.root;
  }

  onRemove(): void {
    this.abort.abort();
    this.root.remove();
  }

  /** 回到输出朝向（清零自由偏移）。 */
  reset(): void {
    this.offsetValue = 0;
    this.map.easeTo({bearing: this.baseBearing(), duration: 300});
    this.interacted();
  }

  /** 宿主下发新的输出角度时调用：自由偏移不再有意义。 */
  syncToOutput(): void {
    this.offsetValue = 0;
    this.update();
  }

  translate(): void {
    const text = i18n.t('compass_reset');
    this.button.setAttribute('aria-label', text);
    this.button.title = text;
  }

  private update(): void {
    const bearing = this.map.getBearing();
    this.rose.setAttribute('transform', `rotate(${-bearing} 20 20)`);
    this.offsetValue = normalize(bearing - this.baseBearing());
    this.button.classList.toggle('is-rotated', Math.abs(((this.offsetValue + 180) % 360) - 180) > 0.5);
  }

  private pointerAngle(event: PointerEvent): number {
    const rect = this.button.getBoundingClientRect();
    return Math.atan2(event.clientY - (rect.top + rect.height / 2),
      event.clientX - (rect.left + rect.width / 2)) * 180 / Math.PI;
  }
}
