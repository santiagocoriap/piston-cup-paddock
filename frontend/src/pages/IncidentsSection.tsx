import { useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { api } from '../api/client'
import type { components } from '../api/schema'
import { errorMessage } from '../lib/errors'
import { formatDateTime } from '../lib/format'
import { useLoad } from '../lib/useLoad'
import { fit, polyline, trackOutline, type Point } from '../lib/trackMap'
import { TabEmpty } from './TabEmpty'

type Incidents = components['schemas']['IncidentsOut']
type Incident = components['schemas']['IncidentOut']
type Outcome = 'open' | 'no_action' | 'racing_incident' | 'penalty'

type Filters = { driver: string; attempt: string; lap: string; kind: string; minSpeed: number; outcome: string }
// By default, an incident that a steward dismissed (no penalty) leaves the list and the map.
const NOT_DISMISSED = 'not_dismissed'
const DISMISSED = ['no_action', 'racing_incident']
const NO_FILTERS: Filters = { driver: '', attempt: '', lap: '', kind: '', minSpeed: 0, outcome: NOT_DISMISSED }
const outcomeOf = (incident: Incident) => incident.review?.outcome ?? 'open'
const matches = (incident: Incident, wanted: string) =>
  !wanted || (wanted === NOT_DISMISSED ? !DISMISSED.includes(outcomeOf(incident)) : outcomeOf(incident) === wanted)

/** Incidents from the collector events. Without events, the tab says why it is empty. */
export function IncidentsSection({ roundId }: { roundId: number }) {
  const { t } = useTranslation()
  const load = useLoad(
    () => api.GET('/api/rounds/{round_id}/incidents', { params: { path: { round_id: roundId } } }),
    [roundId],
  )
  const [override, setOverride] = useState<Incidents | null>(null)
  const [filters, setFilters] = useState<Filters>(NO_FILTERS)
  const [selected, setSelected] = useState<number | null>(null)
  const [marked, setMarked] = useState<number[]>([])
  const data = override ?? load.data
  if (!data) return null
  if (!data.has_events) {
    return (
      <TabEmpty
        heading={t('incidents.title')}
        icon="alert"
        title={t('tabEmpty.noCollector')}
        text={t('tabEmpty.incidents')}
      />
    )
  }

  const drivers = [...new Set(data.incidents.flatMap((i) => i.cars))].sort()
  const attempts = [...new Set(data.incidents.map((i) => i.attempt))].sort((a, b) => a - b)
  const laps = [...new Set(data.incidents.map((i) => i.lap).filter((l) => l !== null && l !== undefined))].sort((a, b) => (a as number) - (b as number))
  const shown = data.incidents.filter(
    (i) =>
      (!filters.driver || i.cars.includes(filters.driver)) &&
      (!filters.attempt || String(i.attempt) === filters.attempt) &&
      (!filters.lap || String(i.lap) === filters.lap) &&
      (!filters.kind || i.kind === filters.kind) &&
      i.max_speed >= filters.minSpeed &&
      matches(i, filters.outcome),
  )
  const current = shown.find((i) => i.key === selected) ?? null
  const hidden = filters.outcome === NOT_DISMISSED ? data.incidents.filter((i) => !matches(i, NOT_DISMISSED)).length : 0
  const set = (name: keyof Filters, value: string) =>
    setFilters((old) => ({ ...old, [name]: name === 'minSpeed' ? Number(value) : value }))

  return (
    <section aria-label={t('incidents.title')}>
      <h2>{t('incidents.title')}</h2>
      <p className="muted">{t('incidents.policy', { seconds: data.gap_seconds })}</p>
      <div className="forms" role="group" aria-label={t('incidents.filters')}>
        <label>
          {t('incidents.driver')}
          <select value={filters.driver} onChange={(e) => set('driver', e.target.value)}>
            <option value="">{t('incidents.all')}</option>
            {drivers.map((name) => (
              <option key={name}>{name}</option>
            ))}
          </select>
        </label>
        <label>
          {t('incidents.attempt')}
          <select value={filters.attempt} onChange={(e) => set('attempt', e.target.value)}>
            <option value="">{t('incidents.all')}</option>
            {attempts.map((n) => (
              <option key={n} value={n}>
                {n}
              </option>
            ))}
          </select>
        </label>
        <label>
          {t('incidents.lap')}
          <select value={filters.lap} onChange={(e) => set('lap', e.target.value)}>
            <option value="">{t('incidents.all')}</option>
            {laps.map((n) => (
              <option key={String(n)} value={String(n)}>
                {n}
              </option>
            ))}
          </select>
        </label>
        <label>
          {t('incidents.kindLabel')}
          <select value={filters.kind} onChange={(e) => set('kind', e.target.value)}>
            <option value="">{t('incidents.all')}</option>
            <option value="car">{t('incidents.kind.car')}</option>
            <option value="env">{t('incidents.kind.env')}</option>
          </select>
        </label>
        <label>
          {t('incidents.minSpeed', { value: filters.minSpeed })}
          <input type="range" min={0} max={200} step={10} value={filters.minSpeed} onChange={(e) => set('minSpeed', e.target.value)} />
        </label>
        <label>
          {t('incidents.outcomeLabel')}
          <select value={filters.outcome} onChange={(e) => set('outcome', e.target.value)}>
            <option value={NOT_DISMISSED}>{t('incidents.notDismissed')}</option>
            <option value="">{t('incidents.all')}</option>
            {(['open', 'no_action', 'racing_incident', 'penalty'] as const).map((o) => (
              <option key={o} value={o}>
                {t(`incidents.outcome.${o}`)}
              </option>
            ))}
          </select>
        </label>
      </div>
      <IncidentMap roundId={roundId} incidents={shown} selected={selected} onSelect={setSelected} />
      {data.can_review && shown.length > 0 && (
        <ManyReviews
          roundId={roundId}
          shownKeys={shown.map((i) => i.key)}
          marked={marked}
          onMarked={setMarked}
          onChange={(next) => {
            setOverride(next)
            setMarked([])
          }}
        />
      )}
      {hidden > 0 && <p className="muted">{t('incidents.hidden', { count: hidden })}</p>}
      <ul className="incident-list">
        {shown.map((incident) => (
          <li key={incident.key} className={data.can_review ? 'with-mark' : undefined}>
            {data.can_review && (
              <input
                type="checkbox"
                checked={marked.includes(incident.key)}
                aria-label={t('incidents.mark', { cars: incident.cars.join(' + '), lap: incident.lap ?? '—' })}
                onChange={(e) =>
                  setMarked((old) => (e.target.checked ? [...old, incident.key] : old.filter((k) => k !== incident.key)))
                }
              />
            )}
            <button
              type="button"
              className={incident.key === selected ? 'incident-row on' : 'incident-row'}
              onClick={() => setSelected(incident.key)}
              aria-pressed={incident.key === selected}
            >
              <span className={`incident-dot ${incident.kind}`} aria-hidden="true" />
              <span className="incident-text">
                {t('incidents.summary', {
                  attempt: incident.attempt,
                  lap: incident.lap ?? '—',
                  cars: incident.cars.join(' + '),
                  speed: Math.round(incident.max_speed),
                })}
              </span>
              {incident.attempt < data.last_start && <span className="badge">{t('incidents.beforeRestart')}</span>}
              <span className="badge">{t(`incidents.kind.${incident.kind}`)}</span>
              <span className="badge">{t(`incidents.outcome.${incident.review?.outcome ?? 'open'}`)}</span>
            </button>
          </li>
        ))}
      </ul>
      {current && (
        <IncidentDetail
          key={current.key}
          roundId={roundId}
          incident={current}
          canReview={data.can_review}
          onChange={setOverride}
        />
      )}
    </section>
  )
}

/** The same review for all the marked incidents, so a steward does not go one by one. */
function ManyReviews({
  roundId,
  shownKeys,
  marked,
  onMarked,
  onChange,
}: {
  roundId: number
  shownKeys: number[]
  marked: number[]
  onMarked: (keys: number[]) => void
  onChange: (next: Incidents) => void
}) {
  const { t } = useTranslation()
  const [outcome, setOutcome] = useState<Outcome>('no_action')
  const [note, setNote] = useState('')
  const [error, setError] = useState<string | null>(null)
  const count = marked.filter((key) => shownKeys.includes(key)).length
  const allMarked = count === shownKeys.length

  async function apply() {
    setError(null)
    const { data, error: failed } = await api.PUT('/api/rounds/{round_id}/incidents/review', {
      params: { path: { round_id: roundId } },
      body: { keys: marked.filter((key) => shownKeys.includes(key)), outcome, note },
    })
    if (data) {
      onChange(data)
      setNote('')
    } else setError(errorMessage(t, failed))
  }

  return (
    <div className="incident-many" role="group" aria-label={t('incidents.many')}>
      <label className="incident-many-all">
        <input type="checkbox" checked={allMarked} onChange={() => onMarked(allMarked ? [] : shownKeys)} />
        {t('incidents.markAll', { count: shownKeys.length })}
      </label>
      <label>
        {t('incidents.outcomeLabel')}
        <select value={outcome} onChange={(e) => setOutcome(e.target.value as Outcome)}>
          {(['open', 'no_action', 'racing_incident', 'penalty'] as const).map((o) => (
            <option key={o} value={o}>
              {t(`incidents.outcome.${o}`)}
            </option>
          ))}
        </select>
      </label>
      <label>
        {t('incidents.note')}
        <input value={note} maxLength={1000} onChange={(e) => setNote(e.target.value)} />
      </label>
      <button type="button" disabled={count === 0} onClick={apply}>
        {t('incidents.applyMany', { count })}
      </button>
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
    </div>
  )
}

/** A heatmap and markers at the world position of the first event, on a drawing of the track
 *  from the recorded positions. */
function IncidentMap({
  roundId,
  incidents,
  selected,
  onSelect,
}: {
  roundId: number
  incidents: Incident[]
  selected: number | null
  onSelect: (key: number) => void
}) {
  const { t } = useTranslation()
  const replay = useLoad(
    () => api.GET('/api/rounds/{round_id}/replay', { params: { path: { round_id: roundId } } }),
    [roundId],
  )
  const map = useLoad(
    () => api.GET('/api/rounds/{round_id}/track-map', { params: { path: { round_id: roundId } } }),
    [roundId],
  )
  const outline = trackOutline(map.data, replay.data?.cars ?? [])
  const placed = incidents.filter((i) => i.x !== null && i.x !== undefined && i.z !== null && i.z !== undefined)
  if (placed.length === 0 && outline.length === 0) return <p className="muted">{t('incidents.noPositions')}</p>
  const at = (i: Incident): Point => ({ x: i.x as number, z: i.z as number })
  const size = 400
  const place = fit([...outline, ...placed.map(at)], size, 20)
  return (
    <figure className="incident-map">
      <svg viewBox={`0 0 ${size} ${size}`} role="img" aria-label={t('incidents.map')}>
        {outline.length > 0 && <polyline className="track-line" points={polyline(outline, place)} />}
        {placed.map((i) => {
          const [cx, cy] = place(at(i))
          return <circle key={`heat-${i.key}`} cx={cx} cy={cy} r={24} className="heat" />
        })}
        {placed.map((i) => {
          const [cx, cy] = place(at(i))
          return (
            <circle
              key={i.key}
              cx={cx}
              cy={cy}
              r={i.key === selected ? 8 : 6}
              className={`marker ${i.kind}`}
              role="button"
              tabIndex={0}
              aria-label={i.cars.join(' + ')}
              onClick={() => onSelect(i.key)}
              onKeyDown={(e) => e.key === 'Enter' && onSelect(i.key)}
            />
          )
        })}
      </svg>
      <figcaption className="muted">{t(outline.length > 0 ? 'incidents.mapHelp' : 'incidents.mapHelpNoTrack')}</figcaption>
    </figure>
  )
}

function IncidentDetail({
  roundId,
  incident,
  canReview,
  onChange,
}: {
  roundId: number
  incident: Incident
  canReview: boolean
  onChange: (next: Incidents) => void
}) {
  const { t, i18n } = useTranslation()
  const [error, setError] = useState<string | null>(null)

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const { data, error } = await api.PUT('/api/rounds/{round_id}/incidents/{key}/review', {
      params: { path: { round_id: roundId, key: incident.key } },
      body: { outcome: form.get('outcome') as Outcome, note: String(form.get('note') ?? '') },
    })
    if (data) onChange(data)
    else setError(errorMessage(t, error))
  }

  return (
    <div className="card" role="region" aria-label={t('incidents.detail')}>
      <h3>{t('incidents.detail')}</h3>
      <ul>
        {incident.events.map((e) => (
          <li key={e.id}>
            {formatDateTime(e.at, i18n.language)} · {e.car}
            {e.other ? ` ↔ ${e.other}` : ` · ${t('incidents.kind.env')}`} · {Math.round(e.speed_kmh)} km/h
          </li>
        ))}
      </ul>
      {incident.review && (
        <p>
          {t(`incidents.outcome.${incident.review.outcome}`)}
          {incident.review.note && ` — ${incident.review.note}`}{' '}
          <span className="muted">({incident.review.reviewed_by})</span>
        </p>
      )}
      {canReview && (
        <form onSubmit={save} aria-label={t('incidents.review')}>
          <label>
            {t('incidents.outcomeLabel')}
            <select name="outcome" defaultValue={incident.review?.outcome ?? 'open'}>
              {(['open', 'no_action', 'racing_incident', 'penalty'] as const).map((o) => (
                <option key={o} value={o}>
                  {t(`incidents.outcome.${o}`)}
                </option>
              ))}
            </select>
          </label>
          <label>
            {t('incidents.note')}
            <textarea name="note" defaultValue={incident.review?.note ?? ''} maxLength={1000} />
          </label>
          <button type="submit">{t('incidents.saveReview')}</button>
        </form>
      )}
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
    </div>
  )
}
