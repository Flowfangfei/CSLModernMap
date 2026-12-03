import {i18n} from './i18n';
import './inspector-card.css';

/** 把内部标识清理成可读文本：`cs2::Assets.NAME[EU Commercial Low]` → `EU Commercial Low`。 */
export function readableLabel(value: unknown): string {
  const text = String(value ?? '').trim();
  if (!text) return '';
  const bracket = text.match(/^(?:[A-Za-z0-9_:.*\-]*\[)([^\]]+)\]$/);
  if (bracket) return bracket[1];
  return text.replace(/^cs2::/, '').replace(/^[a-z]+::/, '');
}

/** 各对象类型在卡片中展示的属性（按顺序；键为 i18n 后缀，缺失的属性不显示）。 */
const ROWS: Record<string, Array<[key: string, label: string]>> = {
  poi: [['category', 'category'], ['kind', 'kind'], ['semanticLevel', 'level'], ['servingLineIds', 'lines']],
  transit_station: [['category', 'category'], ['kind', 'kind'], ['servingLineIds', 'lines'], ['semanticLevel', 'level']],
  transit_line: [['kind', 'kind'], ['color', 'color']],
  building: [['category', 'category'], ['role', 'role'], ['service', 'service'], ['subService', 'service']],
  road: [['level', 'level'], ['width', 'width'], ['carAccess', 'access'], ['carSpeed', 'speed']],
  railway: [['kind', 'kind']],
  zone: [['kind', 'kind'], ['zoneKind', 'kind']],
  district: [['kind', 'kind'], ['zoneKind', 'kind']],
};

/**
 * 对象信息卡片：点击地图对象后，在查看器内直接显示名称与关键属性。
 *
 * 宿主（桌面查看器）有自己的检查器面板，卡片只在单文件网页导出等无宿主场景显示，
 * 让那些地图上没有直接标出名称的 POI 也能点开查看。
 */
export class InspectorCard {
  private readonly root = document.createElement('aside');
  private readonly title = document.createElement('h3');
  private readonly subtitle = document.createElement('div');
  private readonly rows = document.createElement('dl');
  private readonly close = document.createElement('button');

  constructor(private readonly onClosed: () => void) {
    this.root.className = 'map-inspector-card';
    this.root.setAttribute('role', 'dialog');
    this.root.setAttribute('aria-label', i18n.t('inspector_title'));
    this.root.hidden = true;
    const heading = document.createElement('div');
    heading.className = 'map-inspector-heading';
    this.close.type = 'button';
    this.close.className = 'map-inspector-close';
    this.close.textContent = '×';
    this.close.setAttribute('aria-label', i18n.t('inspector_close'));
    this.close.onclick = () => this.hide(true);
    heading.append(this.title, this.close);
    this.subtitle.className = 'map-inspector-subtitle';
    this.root.append(heading, this.subtitle, this.rows);
  }

  mount(parent: HTMLElement): void { parent.append(this.root); }

  get visible(): boolean { return !this.root.hidden; }

  show(feature: any, objectType: string, note?: string): void {
    const properties = feature?.properties ?? {};
    const name = readableLabel(properties.name || properties.displayName)
      || (objectType === 'poi' || objectType === 'transit_station' ? readableLabel(properties.category) : '');
    this.title.textContent = name || i18n.t('inspector_unnamed');
    this.subtitle.textContent = [i18n.t(`inspector_type_${objectType}`) || objectType, note].filter(Boolean).join(' · ');
    this.rows.replaceChildren();
    for (const [key, label] of ROWS[objectType] ?? []) {
      const raw = properties[key];
      if (raw == null || raw === '' || (Array.isArray(raw) && !raw.length)) continue;
      const dt = document.createElement('dt');
      dt.textContent = i18n.t(`inspector_${label}`);
      const dd = document.createElement('dd');
      if (key === 'servingLineIds') dd.textContent = i18n.t('inspector_lines', {count: (raw as unknown[]).length});
      else if (key === 'carAccess') dd.textContent = this.accessText(raw);
      else if (key === 'carSpeed') dd.textContent = this.speedText(raw);
      else if (key === 'color') dd.textContent = Array.isArray(raw) ? `#${(raw as number[]).slice(0, 3).map(v => Number(v).toString(16).padStart(2, '0')).join('')}` : String(raw);
      else dd.textContent = readableLabel(raw);
      this.rows.append(dt, dd);
    }
    this.root.hidden = false;
  }

  hide(notify: boolean): void {
    if (this.root.hidden && !notify) return;
    this.root.hidden = true;
    if (notify) this.onClosed();
  }

  translate(): void {
    this.root.setAttribute('aria-label', i18n.t('inspector_title'));
    this.close.setAttribute('aria-label', i18n.t('inspector_close'));
  }

  private accessText(raw: unknown): string {
    const access = raw as {forward?: string; backward?: string};
    if (!access || typeof access !== 'object') return String(raw);
    return `↑ ${readableLabel(access.forward)}  ↓ ${readableLabel(access.backward)}`;
  }

  private speedText(raw: unknown): string {
    const speed = raw as {forward?: number | null; backward?: number | null; unit?: string};
    if (!speed || typeof speed !== 'object') return String(raw);
    const format = (value: number | null | undefined) => value == null ? '—' : `${Number(value).toFixed(1)} ${speed.unit ?? 'm/s'}`;
    return `↑ ${format(speed.forward)}  ↓ ${format(speed.backward)}`;
  }
}
