import {
  ActionIcon, Alert, Badge, Box, Button, Card, Center, Checkbox, Chip, Code, Collapse, Divider, Group,
  Image, Loader, Modal, NumberInput, ScrollArea, Select, SimpleGrid, Stack,
  Stepper, Switch, Text, TextInput, Textarea, ThemeIcon, Title, Tooltip, UnstyledButton,
} from '@mantine/core';
import { notifications } from '@mantine/notifications';
import { Dropzone } from '@mantine/dropzone';
import { useDisclosure } from '@mantine/hooks';
import {
  IconAlertCircle, IconAlertTriangle, IconArrowRight, IconCheck, IconChevronDown, IconCopy, IconDeviceTv,
  IconDownload, IconExternalLink, IconPlayerPlay, IconRefresh, IconRobot, IconSearch, IconSparkles,
  IconStack2, IconUpload, IconWand, IconX,
} from '@tabler/icons-react';
import { useEffect, useRef, useState } from 'react';
import {
  api, streamPipeline, ConnectionLost, StreamEvent, PlexCollection, PlexLibrary, CollectionSelection,
  LibraryFacets, CandidateSpec, CandidateKind, EntityFacet, GenreDecadeFacet, BlendFacet, ValidateResult,
  FillerList, Commercials, TvMovieGenreFacet, PlannerStateFile, ProgrammingBlock,
  FranchiseCandidate, DeployPreviewResult, ThemeFacet, FailedChannel,
} from '../api/client';
import TerminalOutput from '../components/TerminalOutput';

// Copy text to the clipboard with a fallback for insecure contexts (plain HTTP on a
// non-localhost origin, where navigator.clipboard is undefined). Shows a notification
// on success or failure so the button is never silently dead.
async function copyText(text: string, label = 'Copied'): Promise<void> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      const ok = document.execCommand('copy');
      document.body.removeChild(ta);
      if (!ok) throw new Error('copy command failed');
    }
    notifications.show({ message: label, color: 'green', icon: <IconCheck size={14} /> });
  } catch {
    notifications.show({ message: 'Copy failed — select and copy manually', color: 'red' });
  }
}

// ── Types ────────────────────────────────────────────────────────────────────────

type Method = 'build' | 'collections';

// Setup carries the upfront decisions through the whole flow.
interface SetupState {
  mode: 'nuke' | 'edit';
  method: Method;
  includeCollections: boolean;
  fetchArt: boolean;
  protectedNums: number[];
  start: number;
}

// Stable candidate ids for the selected-map.
const cid = {
  genre: (t: string) => `g:${t}`,
  gd: (t: string, d: number) => `gd:${t}:${d}`,
  blend: (a: string, b: string) => `b:${[a, b].sort().join('|')}`,
  studio: (v: string) => `studio:${v}`,
  director: (v: string) => `dir:${v}`,
  actor: (v: string) => `actor:${v}`,
  tv: (g: string) => `tv:${g}`,
  marathon: (t: string) => `m:${t}`,
  tvmix: (g: string) => `tvm:${g}`,
  network: (v: string) => `net:${v}`,
  progblock: (n: string) => `pb:${n}`,
  franchise: (n: string) => `fr:${n}`,
  theme: (n: string) => `theme:${n}`,
  country: (v: string) => `country:${v}`,
  mood: (v: string) => `mood:${v}`,
  style: (v: string) => `style:${v}`,
};

interface PlannerState {
  loaded: boolean;
  facets: LibraryFacets | null;
  activeGenres: Record<string, boolean>;   // genre tag → in play
  activeDecades: Record<string, boolean>;  // decade label → in play
  selected: Record<string, CandidateSpec>; // candidate id → spec (checked)
  curate: Record<string, boolean>;         // candidate id → "let AI split by tone"
}

// ── Shared helpers ─────────────────────────────────────────────────────────────

function ResultsCard({ title, subtitle, warn, children }: { title: string; subtitle?: string; warn?: boolean; children: React.ReactNode }) {
  return (
    <Card withBorder p="lg">
      <Group gap="sm" mb="lg" wrap="nowrap">
        <ThemeIcon color={warn ? 'yellow' : 'green'} variant="light" size="xl" radius="xl" style={{ flexShrink: 0 }}>
          {warn ? <IconAlertCircle size={20} /> : <IconCheck size={20} />}
        </ThemeIcon>
        <Box>
          <Text fw={700} size="lg">{title}</Text>
          {subtitle && <Text size="sm" c="dimmed">{subtitle}</Text>}
        </Box>
      </Group>
      {children}
    </Card>
  );
}

function parseRunStats(lines: string[]) {
  const summaryLine = lines.slice().reverse().find(l => l.includes('Done:'));
  // Nuke deploy: "Done: N created, N skipped"
  const m = summaryLine?.match(/Done:\s*(\d+) created,\s*(\d+) skipped/);
  if (m) return { created: parseInt(m[1]), skipped: parseInt(m[2]), updated: null, deleted: null };
  // Surgical deploy: "Done: N created, N deleted, N updated, N unchanged"
  const ms = summaryLine?.match(/Done:\s*(\d+) created,\s*(\d+) deleted,\s*(\d+) updated,\s*(\d+) unchanged/);
  if (ms) return { created: parseInt(ms[1]), skipped: 0, deleted: parseInt(ms[2]), updated: parseInt(ms[3]) };
  return { created: null, skipped: null, deleted: null, updated: null };
}

// ── Setup screen ───────────────────────────────────────────────────────────────

function MethodCard({ icon, title, desc, active, onClick }: {
  icon: React.ReactNode; title: string; desc: string; active: boolean; onClick: () => void;
}) {
  return (
    <Card
      withBorder p="md" onClick={onClick}
      style={{
        cursor: 'pointer',
        borderColor: active ? 'var(--mantine-color-orange-5)' : undefined,
        backgroundColor: active ? 'var(--surface-sunken)' : undefined,
      }}
    >
      <Group gap="sm" wrap="nowrap">
        <ThemeIcon color={active ? 'orange' : 'gray'} variant="light" size="lg" radius="md" style={{ flexShrink: 0 }}>
          {icon}
        </ThemeIcon>
        <Box>
          <Text fw={700} size="sm">{title}</Text>
          <Text size="xs" c="dimmed">{desc}</Text>
        </Box>
      </Group>
    </Card>
  );
}

function ModeCard({ icon, title, desc, active, onClick }: {
  icon: React.ReactNode; title: string; desc: string; active: boolean; onClick: () => void;
}) {
  return (
    <UnstyledButton onClick={onClick} style={{ display: 'block', width: '100%' }}>
      <Card
        withBorder p="lg"
        style={{
          cursor: 'pointer',
          borderColor: active ? 'var(--mantine-color-orange-5)' : 'var(--border-subtle)',
          backgroundColor: active ? 'var(--surface-sunken)' : undefined,
          transition: 'border-color .12s, background-color .12s',
        }}
      >
        <Group gap="md" wrap="nowrap">
          <ThemeIcon color={active ? 'orange' : 'gray'} variant={active ? 'filled' : 'light'} size={40} radius="md" style={{ flexShrink: 0 }}>
            {icon}
          </ThemeIcon>
          <Box>
            <Text fw={700} size="md">{title}</Text>
            <Text size="sm" c="dimmed">{desc}</Text>
          </Box>
        </Group>
      </Card>
    </UnstyledButton>
  );
}

function SetupStep({ setup, server, onServer, onChange, onDone, onNuke }: {
  setup: SetupState;
  server: string | null;                          // which server this run is for; null = not known
  onServer: (server: string | null) => void;
  onChange: (patch: Partial<SetupState>) => void;
  onDone: () => void;
  onNuke: () => void;
}) {
  const [hasTmdb, setHasTmdb] = useState(false);
  // Nuke wording names the servers when both are set up or channels.json holds another
  // server's channels (a Nuke keeps those). Otherwise today's text, unchanged.
  const [serverInfo, setServerInfo] = useState<{ both: boolean; kept: number[] }>({ both: false, kept: [] });
  const [tunarrChannels, setTunarrChannels] = useState<{ number: number; name: string }[]>([]);
  const [recorded, setRecorded] = useState<Set<string>>(new Set());   // channelKey of channels.json's channels
  const [sourceTypes, setSourceTypes] = useState<string[] | null>(null);   // null = couldn't be read
  const [checkedNums, setCheckedNums] = useState<Set<number>>(new Set());
  const [loading, setLoading] = useState(true);
  const [advancedOpen, setAdvancedOpen] = useState(false);

  const channelKey = (c: { number: number; name: string }) => `${c.number} ${(c.name ?? '').trim().toLowerCase()}`;

  // Edit mode: start = highest kept channel + 1 (no rounding).
  // Nuke mode: start = 1.
  function calcStart(mode: 'nuke' | 'edit', checked: Set<number>): number {
    if (mode === 'nuke' || checked.size === 0) return 1;
    return Math.max(...checked) + 1;
  }

  function load() {
    setLoading(true);
    Promise.all([
      api.getConfigStatus().then(s => {
        setHasTmdb(s.has_tmdb);
        setServerInfo({ both: (s.servers ?? []).length > 1, kept: s.kept_channel_numbers ?? [] });
        onServer(s.run_server ?? null);
      }).catch(() => onServer(null)),
      api.getChannels().then(f => setRecorded(new Set((f.channels ?? []).map(channelKey)))).catch(() => {}),
      api.getTunarrSourceTypes().then(setSourceTypes).catch(() => {}),
      api.getTunarrChannels().then(chs => {
        const sorted = [...chs].sort((a, b) => a.number - b.number);
        setTunarrChannels(sorted);
        const all = new Set(sorted.map(c => c.number));
        setCheckedNums(all);
        // Default to Edit if there are existing channels, Nuke if starting fresh.
        const defaultMode: 'nuke' | 'edit' = sorted.length > 0 ? 'edit' : 'nuke';
        onChange({ mode: defaultMode, protectedNums: [...all], start: calcStart(defaultMode, all) });
      }).catch(() => {}),
    ]).finally(() => setLoading(false));
  }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(load, []);

  // If no TMDB key, art can't be on.
  useEffect(() => {
    if (!hasTmdb && setup.fetchArt) onChange({ fetchArt: false });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasTmdb]);

  function setMode(mode: 'nuke' | 'edit') {
    const nums = mode === 'nuke' ? new Set<number>() : new Set(tunarrChannels.map(c => c.number));
    setCheckedNums(nums);
    onChange({ mode, protectedNums: [...nums], start: calcStart(mode, nums) });
    if (mode === 'nuke') onNuke();
  }

  function toggleChannel(num: number, checked: boolean) {
    const next = new Set(checkedNums);
    if (checked) next.add(num); else next.delete(num);
    setCheckedNums(next);
    onChange({ protectedNums: [...next], start: calcStart(setup.mode, next) });
  }

  function setAll(on: boolean) {
    const next = on ? new Set(tunarrChannels.map(c => c.number)) : new Set<number>();
    setCheckedNums(next);
    onChange({ protectedNums: [...next], start: calcStart(setup.mode, next) });
  }

  const checkedCount = checkedNums.size;
  const isEdit = setup.mode === 'edit';
  const nameServers = serverInfo.both || serverInfo.kept.length > 0;
  const runName = server === 'jellyfin' ? 'Jellyfin' : 'Plex';
  const keptName = server === 'jellyfin' ? 'Plex' : 'Jellyfin';
  const keptSet = new Set(serverInfo.kept);
  const keptCount = tunarrChannels.filter(c => keptSet.has(c.number)).length;
  const wipedCount = tunarrChannels.length - keptCount;
  // If Tunarr has other servers' sources, a Nuke also keeps channels that play from one though
  // no record says so. Finding out which means reading each one from Tunarr, so that waits
  // for the deploy preview; here we only avoid claiming they will be wiped.
  const upTo = sourceTypes === null || sourceTypes.some(t => t !== server);
  const unrecordedCount = !upTo ? 0 : tunarrChannels.filter(c => !keptSet.has(c.number) && !recorded.has(channelKey(c))).length;
  const unrecordedNote = unrecordedCount > 0
    ? ` Programmarr has no record of ${unrecordedCount} of them: any that play from a server other than ${runName} are kept.`
    : '';

  // Never guess: this server is what gets built, wiped and deployed.
  if (!loading && server === null) {
    return (
      <Alert color="red" variant="light" icon={<IconAlertCircle size={16} />} title="Could not load your setup">
        Programmarr didn’t say which media server to build for, so you can’t start yet.
        <Box mt="sm"><Button size="xs" variant="light" color="red" leftSection={<IconRefresh size={13} />} onClick={load}>Try again</Button></Box>
      </Alert>
    );
  }

  return (
    <Stack gap="lg">
      {/* Primary binary: Nuke vs Edit */}
      {!loading && tunarrChannels.length > 0 && (
        <Card withBorder p="md">
          <Text fw={700} mb="sm">How do you want to deploy?</Text>
          <SimpleGrid cols={{ base: 1, sm: 2 }} spacing="sm">
            <ModeCard
              icon={<IconX size={22} />}
              title="🧨 Nuke and start over"
              desc={nameServers
                ? `Wipe all ${runName} channels and build fresh. Your ${keptName} channels and Planner picks are kept.`
                : 'Wipe all managed channels and build fresh from 1. Your Planner picks are kept.'}
              active={setup.mode === 'nuke'}
              onClick={() => setMode('nuke')}
            />
            <ModeCard
              icon={<IconWand size={22} />}
              title="✏️ Add / edit what you've got"
              desc="Keep your existing channels. Restore prior Planner picks, add new ones, update or remove channels surgically."
              active={setup.mode === 'edit'}
              onClick={() => setMode('edit')}
            />
          </SimpleGrid>
          {isEdit && (
            <Text size="xs" c="dimmed" mt="xs">
              New channels will be numbered from #{setup.start} (above your existing {checkedCount} channels).
            </Text>
          )}
        </Card>
      )}

      {/* Method */}
      <Card withBorder p="md">
        <Text fw={700} mb="sm">What do you want to do?</Text>
        <SimpleGrid cols={{ base: 1, sm: 2 }} spacing="sm">
          <MethodCard
            icon={<IconWand size={18} />} title="Build a lineup"
            desc="Compose curated channels from your library — genres, decades, blends, studios, directors, actors."
            active={setup.method === 'build'} onClick={() => onChange({ method: 'build' })}
          />
          <MethodCard
            icon={<IconStack2 size={18} />} title="Just my collections"
            desc="One channel per Plex collection. Skips the library scan."
            active={setup.method === 'collections'} onClick={() => onChange({ method: 'collections' })}
          />
        </SimpleGrid>
      </Card>

      {/* Options */}
      <Card withBorder p="md">
        <Text fw={700} mb="sm">Options</Text>
        <Stack gap="sm">
          {setup.method !== 'collections' && (
            <Checkbox
              label="Also add channels from my Plex collections"
              description="You'll choose which ones before deploying."
              checked={setup.includeCollections}
              onChange={(e) => onChange({ includeCollections: e.currentTarget.checked })}
            />
          )}
          <Tooltip
            label="Add a TMDB API key in Settings to enable channel art"
            disabled={hasTmdb} withArrow
          >
            <Checkbox
              label="Fetch channel art from TMDB"
              description="Downloads real show/movie logos for solo-title channels after deploy."
              checked={setup.fetchArt}
              disabled={!hasTmdb}
              onChange={(e) => onChange({ fetchArt: e.currentTarget.checked })}
            />
          </Tooltip>
        </Stack>
      </Card>

      {/* Advanced: per-channel force-wipe (Edit mode only) */}
      {isEdit && tunarrChannels.length > 0 && (
        <Card withBorder p="md">
          <UnstyledButton onClick={() => setAdvancedOpen(v => !v)} style={{ width: '100%' }}>
            <Group gap="sm">
              <IconChevronDown size={14} style={{ transform: advancedOpen ? undefined : 'rotate(-90deg)', transition: 'transform .15s' }} />
              <Text fw={600} size="sm">Advanced — force-wipe specific channels</Text>
              <Text size="xs" c="dimmed">(power users)</Text>
            </Group>
          </UnstyledButton>
          <Collapse in={advancedOpen}>
            <Box mt="sm">
              <Text size="xs" c="dimmed" mb="xs">
                Uncheck a channel to force-delete it from Tunarr before deploying. Normally the surgical deploy
                handles this automatically — only use this if you want to remove a channel the Planner still knows about.
              </Text>
              <Group justify="space-between" mb="xs">
                <Text size="xs" fw={600}>Existing channels</Text>
                <Group gap={4}>
                  <Button size="xs" variant="subtle" py={2} onClick={() => setAll(true)}>Keep all</Button>
                  <Button size="xs" variant="subtle" py={2} onClick={() => setAll(false)}>Wipe all</Button>
                </Group>
              </Group>
              {loading ? (
                <Group gap="sm"><Loader size="xs" color="orange" /><Text size="sm" c="dimmed">Checking Tunarr…</Text></Group>
              ) : (
                <>
                  <ScrollArea h={160} style={{ borderRadius: 4, border: '1px solid var(--border-subtle)' }}>
                    <Stack gap={0}>
                      {tunarrChannels.map(c => (
                        <Group key={c.number} gap="xs" px="sm" py={5}
                          style={{ borderBottom: '1px solid var(--border-subtle)', opacity: checkedNums.has(c.number) ? 1 : 0.4 }}>
                          <Checkbox size="xs" checked={checkedNums.has(c.number)}
                            onChange={(e) => toggleChannel(c.number, e.currentTarget.checked)} style={{ flexShrink: 0 }} />
                          <Text size="xs" c="dimmed" w={36} style={{ flexShrink: 0 }}>#{c.number}</Text>
                          <Text size="xs" lineClamp={1}>{c.name}</Text>
                        </Group>
                      ))}
                    </Stack>
                  </ScrollArea>
                  {checkedCount < tunarrChannels.length && (
                    <Text size="xs" c="yellow.5" mt="xs">
                      {tunarrChannels.length - checkedCount} channel{tunarrChannels.length - checkedCount !== 1 ? 's' : ''} will be force-deleted before deploy.
                    </Text>
                  )}
                </>
              )}
            </Box>
          </Collapse>
        </Card>
      )}

      {/* Show channel list in Nuke mode (no channels yet or fresh start) */}
      {(!isEdit || tunarrChannels.length === 0) && !loading && tunarrChannels.length > 0 && (
        <Card withBorder p="md">
          <Text fw={700} mb="sm">Existing Tunarr channels</Text>
          <Text size="sm" c="dimmed">
            {nameServers
              ? <>{upTo && 'Up to '}{wipedCount} existing channel{wipedCount !== 1 ? 's' : ''} will be wiped and rebuilt from scratch.{unrecordedNote}{keptCount > 0 && <> Your {keptCount} {keptName} channel{keptCount !== 1 ? 's are' : ' is'} kept.</>}</>
              : <>{upTo ? 'Up to' : 'All'} {tunarrChannels.length} existing channel{tunarrChannels.length !== 1 ? 's' : ''} will be wiped and rebuilt from scratch.{unrecordedNote}</>}
          </Text>
        </Card>
      )}

      {!loading && tunarrChannels.length === 0 && (
        <Alert color="blue" variant="light">
          No channels in Tunarr yet — starting fresh.
        </Alert>
      )}

      <Group>
        <Button color="orange" rightSection={<IconArrowRight size={15} />} onClick={onDone} disabled={loading}>
          {setup.method === 'collections' ? 'Continue to Collections' : 'Continue to Export'}
        </Button>
      </Group>
    </Stack>
  );
}

// ── Export step ──────────────────────────────────────────────────────────────────

function ExportStep({ server, onDone }: { server: string; onDone: () => void }) {
  const [libraries, setLibraries] = useState<PlexLibrary[]>([]);
  const [libSels, setLibSels] = useState<Record<string, boolean>>({});
  const [libLoading, setLibLoading] = useState(true);
  const [libError, setLibError] = useState<string | null>(null);

  const [lines, setLines] = useState<string[]>([]);
  const [running, setRunning] = useState(false);
  const [done, setDone] = useState(false);
  const [success, setSuccess] = useState(false);
  const [summary, setSummary] = useState<Awaited<ReturnType<typeof api.getCsvInfo>> | null>(null);
  const [noCrossref, setNoCrossref] = useState(false);

  useEffect(() => {
    api.getLibraries(server)
      .then(libs => { setLibraries(libs); setLibSels(Object.fromEntries(libs.map(l => [l.key, true]))); })
      .catch(err => setLibError(err.message))
      .finally(() => setLibLoading(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const movieLibs = libraries.filter(l => l.type === 'movie');
  const tvLibs = libraries.filter(l => l.type === 'show');
  const selectedCount = Object.values(libSels).filter(Boolean).length;

  async function run() {
    // Library keys are prefixed: "plex:{section_key}" for primary Plex, "tunarr:{lib_uuid}" for others.
    const movieSections   = movieLibs.filter(l => libSels[l.key] && l.key.startsWith('plex:')).map(l => l.key.slice(5));
    const tvSections      = tvLibs.filter(l => libSels[l.key] && l.key.startsWith('plex:')).map(l => l.key.slice(5));
    const tunarrMovieLibs = movieLibs.filter(l => libSels[l.key] && l.key.startsWith('tunarr:')).map(l => l.key.slice(7));
    const tunarrTvLibs    = tvLibs.filter(l => libSels[l.key] && l.key.startsWith('tunarr:')).map(l => l.key.slice(7));
    setLines([]); setDone(false); setSummary(null); setRunning(true);
    try {
      const code = await streamPipeline('/pipeline/export', {}, (ev: StreamEvent) => {
        if (ev.type === 'line') setLines(l => [...l, ev.text]);
      }, {
        server,
        no_crossref: noCrossref,
        movie_sections: movieSections,
        tv_sections: tvSections,
        tunarr_movie_libs: tunarrMovieLibs,
        tunarr_tv_libs: tunarrTvLibs,
      });
      const ok = code === 0;
      setSuccess(ok); setDone(true);
      if (ok) setSummary(await api.getCsvInfo());
    } catch (e: any) {
      setLines(l => [...l, `Error: ${e.message}`]); setDone(true); setSuccess(false);
    } finally { setRunning(false); }
  }

  const skipped = (summary?.skipped_movies ?? 0) + (summary?.skipped_shows ?? 0);

  return (
    <Stack gap="md">
      <Card withBorder p="md">
        <Text fw={700} mb={4}>Libraries to scan</Text>
        <Text size="xs" c="dimmed" mb="xs">Pick the libraries holding your movies &amp; shows.</Text>
        <Alert color="yellow" variant="light" icon={<IconAlertTriangle size={16} />} py="xs" mb="sm">
          <Text size="xs">
            <b>Uncheck any commercials, trailers, or bumper libraries.</b> Plex files them as “movies,”
            so they’ll sneak into your channels if left checked — those belong in Tunarr as a filler
            list (the <b>📺 Add commercials</b> toggle, next step).
          </Text>
        </Alert>
        {libLoading && <Group gap="sm"><Loader size="xs" color="orange" /><Text size="sm" c="dimmed">Fetching Plex libraries…</Text></Group>}
        {!libLoading && libError && (
          <Alert color="yellow" variant="light" icon={<IconAlertCircle size={16} />}>
            Could not load libraries — export will auto-detect: {libError}
          </Alert>
        )}
        {!libLoading && !libError && libraries.length > 0 && (
          <SimpleGrid cols={{ base: 1, sm: 2 }} spacing="xs">
            {movieLibs.length > 0 && (
              <Stack gap={6}>
                <Text size="xs" fw={600} c="dimmed" tt="uppercase">Movies</Text>
                {movieLibs.map((lib, i) => (
                  <Box key={lib.key}>
                    {lib.server && (i === 0 || movieLibs[i - 1].server !== lib.server) && (
                      <Divider label={lib.server} labelPosition="left" mt={i === 0 ? 0 : 6} mb={2}
                        styles={{ label: { fontSize: 11, fontWeight: 600 } }} />
                    )}
                    <Checkbox label={lib.title} checked={libSels[lib.key] ?? true}
                      onChange={(e) => { const v = e.currentTarget.checked; setLibSels(s => ({ ...s, [lib.key]: v })); }}
                      size="sm" disabled={running} />
                  </Box>
                ))}
              </Stack>
            )}
            {tvLibs.length > 0 && (
              <Stack gap={6}>
                <Text size="xs" fw={600} c="dimmed" tt="uppercase">TV Shows</Text>
                {tvLibs.map((lib, i) => (
                  <Box key={lib.key}>
                    {lib.server && (i === 0 || tvLibs[i - 1].server !== lib.server) && (
                      <Divider label={lib.server} labelPosition="left" mt={i === 0 ? 0 : 6} mb={2}
                        styles={{ label: { fontSize: 11, fontWeight: 600 } }} />
                    )}
                    <Checkbox label={lib.title} checked={libSels[lib.key] ?? true}
                      onChange={(e) => { const v = e.currentTarget.checked; setLibSels(s => ({ ...s, [lib.key]: v })); }}
                      size="sm" disabled={running} />
                  </Box>
                ))}
              </Stack>
            )}
          </SimpleGrid>
        )}
      </Card>

      <Group align="center">
        <Button leftSection={<IconPlayerPlay size={15} />} color="orange" onClick={run} loading={running}
          disabled={!libLoading && !libError && selectedCount === 0}>
          {running ? 'Exporting…' : done ? 'Re-run Export' : 'Run Export'}
        </Button>
        {done && !success && <Button variant="subtle" color="red" onClick={run}>Retry</Button>}
        <Checkbox label="Skip Tunarr cross-reference" checked={noCrossref}
          onChange={(e) => setNoCrossref(e.currentTarget.checked)} disabled={running} size="sm" />
      </Group>

      {done && success && summary && (
        <Card withBorder p="sm" style={{ background: 'var(--surface-panel)' }}>
          <Group justify="space-between" wrap="nowrap" gap="sm">
            <Group gap="sm" wrap="nowrap">
              <ThemeIcon color="green" variant="light" size="sm" radius="xl" style={{ flexShrink: 0 }}><IconCheck size={12} /></ThemeIcon>
              <Text size="sm" fw={600}>
                {summary.movies ?? '—'} movies · {summary.tv_shows ?? '—'} TV shows · {Math.round((summary.size ?? 0) / 1024)} KB
                {skipped > 0 && <Text span size="sm" c="yellow.4"> · {skipped} skipped (not in Tunarr)</Text>}
              </Text>
            </Group>
            <Button size="xs" color="orange" rightSection={<IconArrowRight size={12} />} onClick={onDone} style={{ flexShrink: 0 }}>Continue</Button>
          </Group>
        </Card>
      )}

      {(running || done) && <TerminalOutput lines={lines} done={done} success={success} />}
    </Stack>
  );
}

// ── Planner v2 — ingredients → curated candidates ────────────────────────────────

function CandRow({ id, label, count, checked, onToggle, curatable, curate, onCurate }: {
  id: string; label: string; count: number; checked: boolean; onToggle: () => void;
  curatable?: boolean; curate?: boolean; onCurate?: () => void;
}) {
  return (
    <Group key={id} gap="xs" wrap="nowrap" py={3} px={6}
      style={{ borderRadius: 4, cursor: 'pointer', backgroundColor: curate ? 'light-dark(var(--mantine-color-grape-1), var(--mantine-color-grape-9))' : checked ? 'var(--surface-sunken)' : undefined }}
      onClick={onToggle}>
      <Checkbox size="xs" checked={checked} readOnly style={{ flexShrink: 0 }} />
      <Text size="xs" style={{ flex: 1, minWidth: 0 }} lineClamp={1}>
        {label}{curate && <Text span c="grape.4" size="xs"> · AI splits by tone</Text>}
      </Text>
      {curatable && checked && onCurate && (
        <Tooltip label={curate ? "AI will split this pool by tone" : "Let AI split this pool by tone"} withArrow>
          <ActionIcon size="sm" variant={curate ? 'filled' : 'subtle'} color="grape" style={{ flexShrink: 0 }}
            onClick={(e) => { e.stopPropagation(); onCurate(); }}>
            <IconSparkles size={13} />
          </ActionIcon>
        </Tooltip>
      )}
      <Text size="xs" c="dimmed" style={{ flexShrink: 0 }}>{count}</Text>
    </Group>
  );
}

function EntitySection({ title, kind, items, makeId, makeName, isSel, onToggle, onAddMany, onDeselect }: {
  title: string; kind: CandidateKind; items: EntityFacet[];
  makeId: (v: string) => string; makeName: (v: string) => string;
  isSel: (id: string) => boolean;
  onToggle: (id: string, spec: CandidateSpec) => void;
  onAddMany: (items: { id: string; spec: CandidateSpec }[]) => void;
  onDeselect?: () => void;
}) {
  const [open, setOpen] = useState(true);
  const [q, setQ] = useState('');
  const filtered = q ? items.filter(i => i.value.toLowerCase().includes(q.toLowerCase())) : items;
  const selN = items.filter(i => isSel(makeId(i.value))).length;
  const addItems: AddItem[] = items.map(i => ({ id: makeId(i.value), spec: { kind, value: i.value, name: makeName(i.value) } }));
  return (
    <Card withBorder p="sm">
      <Group justify="space-between" wrap="nowrap" style={{ cursor: 'pointer' }} onClick={() => setOpen(o => !o)}>
        <Group gap={8} wrap="nowrap" style={{ minWidth: 0 }}>
          <IconChevronDown size={14} style={{ transform: open ? undefined : 'rotate(-90deg)', transition: 'transform .15s', flexShrink: 0 }} />
          <Text fw={600} size="sm" lineClamp={1}>{title} <Text span c="dimmed" size="xs">({items.length})</Text></Text>
          {selN ? <Badge size="xs" color="orange" variant="light" style={{ flexShrink: 0 }}>{selN} added</Badge> : null}
        </Group>
        <Group gap={4} wrap="nowrap" style={{ flexShrink: 0 }}>
          {selN > 0 && onDeselect && (
            <Button size="compact-xs" variant="subtle" color="gray"
              onClick={(e) => { e.stopPropagation(); onDeselect(); }}>Deselect all</Button>
          )}
          <BulkButtons items={addItems} onAdd={onAddMany} />
        </Group>
      </Group>
      <Collapse in={open}>
        <TextInput size="xs" mt="xs" placeholder={`Search ${title.toLowerCase()}…`} value={q}
          onChange={(e) => setQ(e.currentTarget.value)} leftSection={<IconSearch size={13} />} />
        <ScrollArea.Autosize mah={220} mt="xs">
          <Stack gap={0}>
            {filtered.map(i => {
              const id = makeId(i.value);
              return <CandRow key={id} id={id} count={i.count} label={makeName(i.value)} checked={isSel(id)}
                onToggle={() => onToggle(id, { kind, value: i.value, name: makeName(i.value) })} />;
            })}
            {filtered.length === 0 && <Text size="xs" c="dimmed" p="xs">No matches.</Text>}
          </Stack>
        </ScrollArea.Autosize>
        <Group justify="flex-end" mt="xs">
          <Button size="compact-xs" variant="subtle" color="dimmed"
            onClick={(e) => { e.stopPropagation(); setOpen(false); }}>Done</Button>
        </Group>
      </Collapse>
    </Card>
  );
}

type AddItem = { id: string; spec: CandidateSpec };

// Collapsible candidate group with bulk "Top 10" / "Add all" buttons. Bulk-add only
// adds items — it does NOT collapse the category (so the user can see what was added).
function BulkButtons({ items, onAdd }: { items: AddItem[]; onAdd: (i: AddItem[]) => void }) {
  return (
    <Group gap={6} wrap="nowrap" style={{ flexShrink: 0 }}>
      {items.length > 10 && (
        <Button size="compact-xs" variant="subtle" color="gray"
          onClick={(e) => { e.stopPropagation(); onAdd(items.slice(0, 10)); }}>Top 10</Button>
      )}
      <Button size="compact-xs" variant="subtle" color="gray"
        onClick={(e) => { e.stopPropagation(); onAdd(items); }}>Add all</Button>
    </Group>
  );
}

// Category groups start expanded when their section is open. A "Done" button in the
// footer collapses a handled category to its header summary. Re-openable by clicking
// the header. Top 10 / Add all no longer collapse the group.
function CollapsibleSection({ title, count, selectedCount, addItems, onAdd, onDeselect, children }: {
  title: string; count: number; selectedCount?: number;
  addItems?: AddItem[]; onAdd?: (i: AddItem[]) => void; onDeselect?: () => void; children: React.ReactNode | ((q: string) => React.ReactNode);
}) {
  const [open, setOpen] = useState(true);
  const [q, setQ] = useState('');
  const showSearch = count > 20;
  return (
    <Card withBorder p="sm">
      <Group justify="space-between" wrap="nowrap" style={{ cursor: 'pointer' }} onClick={() => setOpen(o => !o)}>
        <Group gap={8} wrap="nowrap" style={{ minWidth: 0 }}>
          <IconChevronDown size={14} style={{ transform: open ? undefined : 'rotate(-90deg)', transition: 'transform .15s', flexShrink: 0 }} />
          <Text fw={600} size="sm" lineClamp={1}>{title} <Text span c="dimmed" size="xs">({count})</Text></Text>
          {selectedCount ? <Badge size="xs" color="orange" variant="light" style={{ flexShrink: 0 }}>{selectedCount} added</Badge> : null}
        </Group>
        <Group gap={4} wrap="nowrap" style={{ flexShrink: 0 }}>
          {selectedCount != null && selectedCount > 0 && onDeselect && (
            <Button size="compact-xs" variant="subtle" color="gray"
              onClick={(e) => { e.stopPropagation(); onDeselect(); }}>Deselect all</Button>
          )}
          {addItems && onAdd && <BulkButtons items={addItems} onAdd={onAdd} />}
        </Group>
      </Group>
      <Collapse in={open}>
        {showSearch && (
          <TextInput
            size="xs"
            mt="xs"
            placeholder="Search…"
            value={q}
            onChange={(e) => setQ(e.currentTarget.value)}
            leftSection={<IconSearch size={13} />}
          />
        )}
        {showSearch ? (
          <ScrollArea.Autosize mah={260} mt="xs">
            {typeof children === 'function' ? children(q) : children}
          </ScrollArea.Autosize>
        ) : (
          typeof children === 'function' ? children('') : children
        )}
        <Group justify="flex-end" mt="xs">
          <Button size="compact-xs" variant="subtle" color="dimmed"
            onClick={(e) => { e.stopPropagation(); setOpen(false); }}>Done</Button>
        </Group>
      </Collapse>
    </Card>
  );
}

// ── Accordion section ─────────────────────────────────────────────────────────
// A top-level section in the Planner's three-part accordion (TV / Movies / TV+Movies).
// Only one section is open at a time (controlled by `openSection` in PlannerStep).
// Each section has a "Done — continue" button in its footer to open the next.
function AccordionSection({ index, openSection, onToggle, onNext, title, hint, selCount, isLast, children }: {
  index: number;
  openSection: number;
  onToggle: (idx: number) => void;
  onNext: (current: number) => void;
  title: string;
  hint?: string;
  selCount: number;
  isLast?: boolean;
  children: React.ReactNode;
}) {
  const open = openSection === index;
  return (
    <Card withBorder p="sm" style={{ borderColor: open ? 'var(--mantine-color-orange-8)' : undefined }}>
      <Group justify="space-between" wrap="nowrap" style={{ cursor: 'pointer' }} onClick={() => onToggle(index)}>
        <Group gap={8} wrap="nowrap" style={{ minWidth: 0 }}>
          <IconChevronDown size={16} style={{ transform: open ? undefined : 'rotate(-90deg)', transition: 'transform .15s', flexShrink: 0 }} />
          <Text fw={700} size="sm">{title}</Text>
          {selCount > 0 && <Badge size="xs" color="orange" variant="filled" style={{ flexShrink: 0 }}>{selCount} picked</Badge>}
          {hint && open && <Text size="xs" c="grape.4" style={{ flexShrink: 0 }}>{hint}</Text>}
        </Group>
      </Group>
      <Collapse in={open}>
        <Box mt="sm">{children}</Box>
        {!isLast && (
          <Group justify="flex-end" mt="sm">
            <Button size="xs" variant="light" color="orange" rightSection={<IconArrowRight size={13} />}
              onClick={(e) => { e.stopPropagation(); onNext(index); }}>
              Done — continue
            </Button>
          </Group>
        )}
      </Collapse>
    </Card>
  );
}

// Curated, recognizable sub-genres (genre∩genre) — only the meaningful ones, named
// properly. Arbitrary pairs like "Action & Comedy" are intentionally excluded.
type SubGenre = { name: string; a: string; b: string };
const SUBGENRES: SubGenre[] = [
  { name: 'Rom-Coms', a: 'Comedy', b: 'Romance' },
  { name: 'Dark Comedies', a: 'Comedy', b: 'Crime' },
  { name: 'Horror Comedies', a: 'Comedy', b: 'Horror' },
  { name: 'Dramedies', a: 'Comedy', b: 'Drama' },
  { name: 'Romantic Dramas', a: 'Romance', b: 'Drama' },
  { name: 'Crime Thrillers', a: 'Crime', b: 'Thriller' },
  { name: 'Crime Dramas', a: 'Crime', b: 'Drama' },
  { name: 'Psychological Thrillers', a: 'Thriller', b: 'Mystery' },
  { name: 'Sci-Fi Action', a: 'Science Fiction', b: 'Action' },
  { name: 'Sci-Fi Horror', a: 'Science Fiction', b: 'Horror' },
  { name: 'Fantasy Adventures', a: 'Fantasy', b: 'Adventure' },
  { name: 'War Dramas', a: 'War', b: 'Drama' },
];

// Expandable card for a single franchise candidate with per-member checkboxes.
function FranchiseCard({ franchise, isSelected, checkedTitles, live, onToggle, onToggleMember, onSetLive }: {
  franchise: FranchiseCandidate;
  isSelected: boolean;
  checkedTitles: string[];
  live?: boolean;
  onToggle: () => void;
  onToggleMember: (title: string) => void;
  onSetLive: (live: boolean) => void;
}) {
  const [open, setOpen] = useState(false);
  const partial = isSelected && checkedTitles.length < franchise.members.length;
  return (
    <Card withBorder p="xs" style={{ borderColor: isSelected ? 'var(--mantine-color-orange-8)' : undefined }}>
      <Group justify="space-between" wrap="nowrap">
        <Group gap="xs" wrap="nowrap" style={{ minWidth: 0, flex: 1, cursor: 'pointer' }} onClick={() => setOpen(o => !o)}>
          <IconChevronDown size={13} style={{ transform: open ? undefined : 'rotate(-90deg)', transition: 'transform .15s', flexShrink: 0 }} />
          <Checkbox
            size="xs"
            checked={isSelected}
            indeterminate={partial}
            onChange={(e) => { e.stopPropagation(); onToggle(); }}
            onClick={(e) => e.stopPropagation()}
            style={{ flexShrink: 0 }}
          />
          <Box style={{ minWidth: 0 }}>
            <Text size="sm" fw={600} lineClamp={1}>{franchise.name}</Text>
            <Text size="xs" c="dimmed">
              {isSelected ? `${checkedTitles.length} of ` : ''}{franchise.members.length} title{franchise.members.length !== 1 ? 's' : ''}
              {franchise.source === 'tmdb' && <Text span c="blue.4"> · TMDB</Text>}
              {franchise.source === 'wikidata' && <Text span c="teal.4"> · Wikidata</Text>}
            </Text>
          </Box>
        </Group>
      </Group>
      <Collapse in={open}>
        <Stack gap={2} mt="xs" pl="md">
          {franchise.members.map((m) => (
            <Group key={m.title} gap="xs" wrap="nowrap">
              <Checkbox
                size="xs"
                checked={checkedTitles.includes(m.title)}
                onChange={() => onToggleMember(m.title)}
              />
              <Text size="xs" lineClamp={1} style={{ flex: 1, minWidth: 0 }}>
                {m.title}{m.year ? <Text span c="dimmed"> ({m.year})</Text> : null}
              </Text>
              <Badge size="xs" variant="outline" color={m.type === 'Movie' ? 'blue' : 'teal'}>
                {m.type === 'Movie' ? 'film' : 'TV'}
              </Badge>
            </Group>
          ))}
          {isSelected && (
            <Switch
              size="xs"
              label="Keep updated"
              description="Deploys live — new library additions to this franchise appear automatically"
              checked={!!live}
              onChange={(e) => onSetLive(e.currentTarget.checked)}
              mt="xs"
            />
          )}
        </Stack>
      </Collapse>
    </Card>
  );
}

function PlannerStep({ server, planner, setPlanner, setup, aiExtras, setAiExtras, onDone }: {
  server: string;
  planner: PlannerState;
  setPlanner: (p: PlannerState | ((prev: PlannerState) => PlannerState)) => void;
  setup: SetupState;
  aiExtras: boolean;
  setAiExtras: (v: boolean) => void;
  onDone: () => void;
}) {
  const [loading, setLoading] = useState(!planner.loaded);
  const [error, setError] = useState<string | null>(null);
  const [building, setBuilding] = useState(false);
  const [showMore, setShowMore] = useState(false);
  // Accordion: which of the three sections (0=TV, 1=Movies, 2=TV+Movies) is open. Section 0 starts open.
  const [openSection, setOpenSection] = useState<number>(0);
  const [resetOpen, { open: openReset, close: closeReset }] = useDisclosure(false);
  function openNext(current: number) { setOpenSection(current + 1); }
  function toggleSection(idx: number) { setOpenSection(s => s === idx ? -1 : idx); }

  // Batch options applied to every channel built here (commercials + auto-update).
  const [fillerLists, setFillerLists] = useState<FillerList[]>([]);
  const [commEnabled, setCommEnabled] = useState(false);
  const [commListId, setCommListId] = useState<string | null>(null);
  const [commPad, setCommPad] = useState('5');
  const [autoUpdate, setAutoUpdate] = useState(false);

  const [programmingBlocks, setProgrammingBlocks] = useState<ProgrammingBlock[]>([]);

  // Franchise state.
  const [franchises, setFranchises] = useState<FranchiseCandidate[]>([]);
  const [franchisesFetched, setFranchisesFetched] = useState(false);
  // Per-franchise member override: franchise name → Set of checked titles (undefined = all checked).
  const [franchiseMemberOverrides, setFranchiseMemberOverrides] = useState<Record<string, Set<string>>>({});

  // TMDB scan state — poll while the background scan is running.
  const [tmdbScanRunning, setTmdbScanRunning] = useState(false);
  const [tmdbScanScanned, setTmdbScanScanned] = useState(0);
  const [tmdbScanTotal, setTmdbScanTotal] = useState(0);
  const tmdbPollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  // TVmaze scan state — poll while the network scan is running.
  const [tvmazeScanRunning, setTvmazeScanRunning] = useState(false);
  const [tvmazeScanScanned, setTvmazeScanScanned] = useState(0);
  const [tvmazeScanTotal, setTvmazeScanTotal] = useState(0);
  const tvmazePollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  // Eager scan: kick off on Planner mount so the scan runs while the user works
  // through the TV and Movies sections.  When done, load franchises immediately.
  useEffect(() => {
    let cancelled = false;

    function stopPoll() {
      if (tmdbPollRef.current !== null) {
        clearInterval(tmdbPollRef.current);
        tmdbPollRef.current = null;
      }
    }

    function loadFranchises() {
      if (franchisesFetched) return;
      setFranchisesFetched(true);
      // Reload facets so the themes list (F11) populates from the fresh enrichment cache.
      api.getFacets().then((freshFacets) => {
        if (!cancelled && freshFacets.exists) {
          setPlanner(prev => ({ ...prev, facets: freshFacets }));
        }
      }).catch(() => { /* non-fatal */ });
      api.getFranchises().then((frs) => {
        if (cancelled) return;
        setFranchises(frs);
        // Edit-mode restore: a saved franchise spec carries a subset of member titles.
        // Reconcile that into the member-override map so per-member checkboxes reflect
        // the saved selection instead of defaulting to all-checked.
        setFranchiseMemberOverrides(prev => {
          const next = { ...prev };
          for (const fr of frs) {
            const sel = planner.selected[cid.franchise(fr.name)];
            if (sel?.titles && sel.titles.length < fr.members.length) {
              next[fr.name] = new Set(sel.titles);
            }
          }
          return next;
        });
      }).catch(() => { if (!cancelled) setFranchises([]); });
    }

    function startPolling() {
      stopPoll();
      tmdbPollRef.current = setInterval(() => {
        api.tmdbScanStatus().then((s) => {
          if (cancelled) { stopPoll(); return; }
          setTmdbScanScanned(s.scanned);
          setTmdbScanTotal(s.total);
          if (s.done || !s.running) {
            setTmdbScanRunning(false);
            stopPoll();
            loadFranchises();
          }
        }).catch(() => {
          stopPoll();
          setTmdbScanRunning(false);
        });
      }, 1500);
    }

    api.startTmdbScan().then((res) => {
      if (cancelled) return;
      if (res.cached) {
        // Cache already valid — fetch franchises immediately.
        loadFranchises();
      } else if (res.running) {
        setTmdbScanRunning(true);
        startPolling();
      } else {
        // No TMDB key or no CSV.  TMDB won't scan, but Wikidata may still have
        // franchises from its own cache (started by the backend on this request).
        // Always call loadFranchises so Wikidata results are shown.
        loadFranchises();
      }
    }).catch(() => {
      if (!cancelled) setFranchisesFetched(true);
    });

    return () => {
      cancelled = true;
      stopPoll();
    };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // TVmaze scan: kick off on Planner mount alongside the TMDB scan.
  // When done (or already cached), facets will include real network data.
  // When the facets are reloaded after scan completion, the networks list populates.
  useEffect(() => {
    let cancelled = false;

    function stopTvmazePoll() {
      if (tvmazePollRef.current !== null) {
        clearInterval(tvmazePollRef.current);
        tvmazePollRef.current = null;
      }
    }

    function startTvmazePoll() {
      stopTvmazePoll();
      tvmazePollRef.current = setInterval(() => {
        api.tvmazeScanStatus().then((s) => {
          if (cancelled) { stopTvmazePoll(); return; }
          setTvmazeScanScanned(s.scanned);
          setTvmazeScanTotal(s.total);
          if (s.done || !s.running) {
            setTvmazeScanRunning(false);
            stopTvmazePoll();
            // Reload facets so the networks list is populated from the fresh cache.
            api.getFacets().then((freshFacets) => {
              if (!cancelled && freshFacets.exists) {
                // Functional update: merge fresh facets into the LATEST planner state,
                // not the stale closure snapshot — otherwise picks made while the scan
                // ran would be reverted (clobbering the sticky picks from F7).
                setPlanner(prev => ({ ...prev, facets: freshFacets }));
              }
            }).catch(() => { /* non-fatal */ });
          }
        }).catch(() => {
          stopTvmazePoll();
          setTvmazeScanRunning(false);
        });
      }, 1500);
    }

    api.startTvmazeScan().then((res) => {
      if (cancelled) return;
      if (res.cached) {
        // Cache already valid — networks will be in the facets on next load.
        setTvmazeScanRunning(false);
      } else if (res.running) {
        setTvmazeScanRunning(true);
        startTvmazePoll();
      }
      // else: no CSV yet — nothing to scan.
    }).catch(() => {
      if (!cancelled) setTvmazeScanRunning(false);
    });

    return () => {
      cancelled = true;
      stopTvmazePoll();
    };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => { api.getFillerLists().then(setFillerLists).catch(() => setFillerLists([])); }, []);

  // Guard: debounced save must not fire before the initial restore completes.
  const restoredRef = useRef(false);

  useEffect(() => {
    // Already loaded (e.g. returning to the Planner step within a session): the picks
    // are in parent state — just mark restore complete so the debounced save can run.
    if (planner.loaded) { setLoading(false); restoredRef.current = true; return; }

    Promise.all([
      api.getFacets(),
      api.getPlannerState(server).catch(() => null),
      api.getProgrammingBlocks().catch(() => [] as ProgrammingBlock[]),
    ])
      .then(([f, savedState, blocks]) => {
        setProgrammingBlocks(blocks);
        if (!f.exists) { setError('Run Export first.'); return; }
        const minItems = f.min_items ?? 5;

        let activeGenres: Record<string, boolean> = {};
        let activeDecades: Record<string, boolean> = {};
        let selected: Record<string, CandidateSpec> = {};
        let curate: Record<string, boolean> = {};

        if (savedState && (savedState as PlannerStateFile).activeGenres) {
          // Restore prior planner intent (any mode — picks are always sticky).
          const s = savedState as PlannerStateFile;
          activeGenres = s.activeGenres;
          activeDecades = s.activeDecades;
          selected = s.selected;
          curate = s.curate;
          setAiExtras(s.aiExtras);
          setCommEnabled(s.commEnabled);
          setCommListId(s.commListId);
          setCommPad(s.commPad || '5');
          setAutoUpdate(s.autoUpdate);
        } else {
          // No saved state: default genres/decades from facets.
          (f.genres?.canonical ?? []).forEach(g => { activeGenres[g.tag] = g.count >= minItems; });
          (f.decades ?? []).forEach(d => { activeDecades[d.label] = true; });
        }

        setPlanner({ ...planner, facets: f, activeGenres, activeDecades, selected, curate, loaded: true });
        restoredRef.current = true;
      })
      .catch(e => setError(e.message))
      .finally(() => setLoading(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const f = planner.facets;
  function patch(p: Partial<PlannerState>) { setPlanner({ ...planner, ...p }); }
  function toggleGenre(tag: string) { patch({ activeGenres: { ...planner.activeGenres, [tag]: !planner.activeGenres[tag] } }); }
  function toggleDecade(label: string) { patch({ activeDecades: { ...planner.activeDecades, [label]: !planner.activeDecades[label] } }); }

  const isSel = (id: string) => id in planner.selected;
  const isCurate = (id: string) => !!planner.curate[id];
  function toggleSel(id: string, spec: CandidateSpec) {
    const next = { ...planner.selected };
    const nextCurate = { ...planner.curate };
    if (id in next) { delete next[id]; delete nextCurate[id]; } else { next[id] = spec; }
    patch({ selected: next, curate: nextCurate });
  }
  function toggleCurate(id: string) { patch({ curate: { ...planner.curate, [id]: !planner.curate[id] } }); }
  function addMany(items: { id: string; spec: CandidateSpec }[]) {
    const next = { ...planner.selected };
    items.forEach(({ id, spec }) => { next[id] = spec; });
    patch({ selected: next });
  }

  function removeMany(ids: string[]) {
    const nextSel = { ...planner.selected };
    const nextCur = { ...planner.curate };
    ids.forEach(id => { delete nextSel[id]; delete nextCur[id]; });
    patch({ selected: nextSel, curate: nextCur });
  }

  // Debounced save: persist the full planner intent 500ms after any change.
  // Guard: skip until the initial restore has completed so we don't clobber the saved file
  // with an empty state on first mount.
  useEffect(() => {
    if (!restoredRef.current) return;
    const stateToSave: PlannerStateFile = {
      activeGenres: planner.activeGenres,
      activeDecades: planner.activeDecades,
      selected: planner.selected,
      curate: planner.curate,
      aiExtras,
      commEnabled,
      commListId,
      commPad,
      autoUpdate,
    };
    const timer = setTimeout(() => {
      api.savePlannerState(stateToSave, server).catch(() => {});
    }, 500);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [planner.activeGenres, planner.activeDecades, planner.selected, planner.curate,
      aiExtras, commEnabled, commListId, commPad, autoUpdate]);

  /** Get the currently-checked member titles for a franchise (defaults to all). */
  function franchiseCheckedTitles(fr: FranchiseCandidate): string[] {
    const override = franchiseMemberOverrides[fr.name];
    if (!override) return fr.members.map(m => m.title);
    return fr.members.map(m => m.title).filter(t => override.has(t));
  }

  /** Toggle a single member within a franchise; update both the override map and the planner spec. */
  function toggleFranchiseMember(fr: FranchiseCandidate, title: string) {
    const allTitles = fr.members.map(m => m.title);
    const prevOverride = franchiseMemberOverrides[fr.name];
    // Materialize: if no override yet, all are checked.
    const current = new Set<string>(prevOverride ?? allTitles);
    if (current.has(title)) { current.delete(title); } else { current.add(title); }
    const nextOverrides = { ...franchiseMemberOverrides, [fr.name]: current };
    setFranchiseMemberOverrides(nextOverrides);
    // Sync planner selection.
    const checkedTitles = allTitles.filter(t => current.has(t));
    const id = cid.franchise(fr.name);
    const nextSelected = { ...planner.selected };
    if (checkedTitles.length === 0) {
      delete nextSelected[id];
    } else {
      nextSelected[id] = { kind: 'franchise' as CandidateKind, name: fr.name, titles: checkedTitles, live: planner.selected[id]?.live };
    }
    patch({ selected: nextSelected });
  }

  /** Set the live flag on a franchise spec without disturbing member titles. */
  function setFranchiseLive(fr: FranchiseCandidate, live: boolean) {
    const id = cid.franchise(fr.name);
    const sel = planner.selected[id];
    if (!sel) return;
    patch({ selected: { ...planner.selected, [id]: { ...sel, live } } });
  }

  /** Toggle the entire franchise (select all / deselect all). */
  function toggleFranchise(fr: FranchiseCandidate) {
    const id = cid.franchise(fr.name);
    const nextSelected = { ...planner.selected };
    if (id in nextSelected) {
      // Deselect: remove from selected and clear member override.
      delete nextSelected[id];
      const nextOverrides = { ...franchiseMemberOverrides };
      delete nextOverrides[fr.name];
      setFranchiseMemberOverrides(nextOverrides);
    } else {
      // Select all members.
      const nextOverrides = { ...franchiseMemberOverrides };
      delete nextOverrides[fr.name]; // clear any partial override → all selected
      setFranchiseMemberOverrides(nextOverrides);
      nextSelected[id] = { kind: 'franchise' as CandidateKind, name: fr.name, titles: fr.members.map(m => m.title), live: planner.selected[id]?.live };
    }
    patch({ selected: nextSelected });
  }

  if (loading) return <Center py="xl"><Stack align="center" gap="sm"><Loader color="orange" /><Text size="sm" c="dimmed">Reading your library…</Text></Stack></Center>;
  if (error || !f) return <Alert color="yellow" variant="light" icon={<IconAlertCircle size={16} />}>{error || 'No library data.'}</Alert>;

  const activeGenreTags = new Set(Object.keys(planner.activeGenres).filter(t => planner.activeGenres[t]));
  const activeDecadeLabels = new Set(Object.keys(planner.activeDecades).filter(l => planner.activeDecades[l]));

  // Build candidate groups from active ingredients.
  const gdName = (label: string, disp: string) => `${label} ${disp}`;
  const genreDecadeByDecade: Record<string, GenreDecadeFacet[]> = {};
  (f.genre_decade ?? []).forEach(c => {
    if (activeGenreTags.has(c.genre) && activeDecadeLabels.has(c.decade_label)) {
      (genreDecadeByDecade[c.decade_label] ||= []).push(c);
    }
  });
  const broadCands = [...(f.genres?.canonical ?? []), ...(f.genres?.more ?? [])].filter(g => activeGenreTags.has(g.tag));
  const selectedCount = Object.keys(planner.selected).length;
  const countSel = (ids: string[]) => ids.filter(id => isSel(id)).length;

  // Curated sub-genres present in the library (matched against the blend pair counts).
  const blendByKey: Record<string, BlendFacet> = {};
  (f.blends ?? []).forEach(b => { blendByKey[[...b.genres].map(g => g.toLowerCase()).sort().join('|')] = b; });
  const subGenres = SUBGENRES
    .map(s => ({ s, blend: blendByKey[[s.a, s.b].map(g => g.toLowerCase()).sort().join('|')] }))
    .filter((x): x is { s: SubGenre; blend: BlendFacet } => !!x.blend);

  // AI-curate picks are NOT built deterministically — they're handed to the AI step
  // to split by tone. Only "exact" picks go to compose.
  const exactSpecs = Object.entries(planner.selected).filter(([id]) => !planner.curate[id]).map(([, spec]) => spec);
  const curateCount = Object.keys(planner.curate).filter(id => planner.curate[id] && id in planner.selected).length;

  async function build() {
    setBuilding(true);
    try {
      const commercials: Commercials | undefined = commEnabled && commListId
        ? { filler_list_id: commListId, filler_list_name: fillerLists.find(f => f.id === commListId)?.name, pad_minutes: Number(commPad) }
        : undefined;
      const r = await api.composeChannels(exactSpecs, setup.start, server, { live: autoUpdate, commercials });
      if (r.skipped.length) notifications.show({ message: `${r.skipped.length} candidate(s) skipped — no matching titles`, color: 'yellow' });
      const extras = [commercials && 'commercials', autoUpdate && 'auto-update'].filter(Boolean).join(' + ');
      notifications.show({ message: `${r.count} channels built${extras ? ` (${extras})` : ''}`, color: 'green', icon: <IconCheck size={14} /> });

      // Persist planner intent so Add/Edit mode can restore it next time.
      const stateToSave: PlannerStateFile = {
        activeGenres: planner.activeGenres,
        activeDecades: planner.activeDecades,
        selected: planner.selected,
        curate: planner.curate,
        aiExtras,
        commEnabled,
        commListId,
        commPad,
        autoUpdate,
      };
      api.savePlannerState(stateToSave, server).catch(() => {});

      onDone();
    } catch (e: any) {
      notifications.show({ message: `Build failed: ${e.message}`, color: 'red', icon: <IconX size={14} /> });
    } finally { setBuilding(false); }
  }

  function doReset() {
    const minItems = f?.min_items ?? 5;
    const defaultGenres: Record<string, boolean> = {};
    const defaultDecades: Record<string, boolean> = {};
    (f?.genres?.canonical ?? []).forEach(g => { defaultGenres[g.tag] = g.count >= minItems; });
    (f?.decades ?? []).forEach(d => { defaultDecades[d.label] = true; });
    patch({ selected: {}, curate: {}, activeGenres: defaultGenres, activeDecades: defaultDecades });
    setAiExtras(false);
    setCommEnabled(false);
    setCommListId(null);
    setCommPad('5');
    setAutoUpdate(false);
    api.deletePlannerState(server).catch(() => {});
    restoredRef.current = false;
    setTimeout(() => { restoredRef.current = true; }, 0);
    closeReset();
  }

  return (
    <Stack gap="lg">
      <Text size="sm" c="dimmed">
        Compose a curated lineup. Pick which genres and decades are in play, then check the specific channels you want —
        tighter cuts (90s Comedy, blends, a studio or director) feel more hand-programmed than one broad “Comedy”.
      </Text>

      {/* AI toggle — at the top so the per-pick ✨ on broad/decade picks is discoverable. */}
      <Card withBorder p="sm" style={{ borderColor: aiExtras ? 'var(--mantine-color-grape-6)' : undefined }}>
        <Switch color="grape" checked={aiExtras}
          onChange={(e) => { const v = e.currentTarget.checked; setAiExtras(v); if (!v) patch({ curate: {} }); }}
          label={<Text size="sm" fw={600}>✨ Bring in AI (optional)</Text>}
          description="Adds an AI step after building — discover channels your picks miss, and split broad pools by tone. With this ON, a grape ✨ appears on each checked broad-genre or decade pick; tap it to hand that pool to the AI instead of building it as one channel." />
      </Card>

      {/* Commercials — between-show filler, applied to every channel built here. */}
      <Card withBorder p="sm" style={{ borderColor: commEnabled ? 'var(--mantine-color-orange-6)' : undefined }}>
        <Switch color="orange" checked={commEnabled}
          onChange={(e) => { const v = e.currentTarget.checked; setCommEnabled(v); if (v && !commListId && fillerLists.length) setCommListId(fillerLists[0].id); }}
          label={<Group gap={6}><IconDeviceTv size={15} /><Text size="sm" fw={600}>📺 Add commercials</Text></Group>}
          description="Plays clips from a Tunarr filler list in a short gap between shows — like real TV. Applies to every channel you build here; tune any of them later on the Channels page." />
        {commEnabled && (
          fillerLists.length === 0 ? (
            <Text size="xs" c="yellow.4" mt="xs">
              No filler lists found in Tunarr — create one first (a library of commercial / bumper clips), then reopen this.
            </Text>
          ) : (
            <Group grow mt="xs" align="start">
              <Select label="Filler list" size="xs"
                data={fillerLists.map(fl => ({ value: fl.id, label: `${fl.name} (${fl.contentCount})` }))}
                value={commListId} onChange={setCommListId} allowDeselect={false} />
              <Select label="Break length" size="xs"
                data={[{ value: '5', label: 'Short (~3 min)' }, { value: '30', label: 'Long (~8 min)' }]}
                value={commPad} onChange={(v) => setCommPad(v || '5')} allowDeselect={false} />
            </Group>
          )
        )}
      </Card>

      {/* Auto-update — mark channels live so they refresh as the library grows. */}
      <Card withBorder p="sm" style={{ borderColor: autoUpdate ? 'var(--mantine-color-teal-6)' : undefined }}>
        <Switch color="teal" checked={autoUpdate}
          onChange={(e) => setAutoUpdate(e.currentTarget.checked)}
          label={<Group gap={6}><IconRefresh size={15} /><Text size="sm" fw={600}>🔄 Keep channels fresh (auto-update)</Text></Group>}
          description="Marks these channels to auto-update — new episodes and matching films appear on their own as your library grows, no redeploy. Runs on a schedule (enable the live updater in Settings)." />
      </Card>

      {/* Ingredients */}
      <Card withBorder p="md">
        <Text fw={700} mb={4}>Genres in play</Text>
        <Group gap="xs" mb="xs">
          {(f.genres?.canonical ?? []).map(g => (
            <Chip key={g.tag} size="sm" color="orange" variant="outline" checked={activeGenreTags.has(g.tag)} onChange={() => toggleGenre(g.tag)}>
              {g.display} <Text span c="dimmed" size="xs">({g.count})</Text>
            </Chip>
          ))}
        </Group>
        {(f.genres?.more ?? []).length > 0 && (
          <>
            <Button variant="subtle" size="xs" color="gray" px={4}
              rightSection={<IconChevronDown size={13} style={{ transform: showMore ? 'rotate(180deg)' : undefined, transition: 'transform .15s' }} />}
              onClick={() => setShowMore(v => !v)}>More genres ({(f.genres?.more ?? []).length})</Button>
            <Collapse in={showMore}>
              <Group gap="xs" mt="xs">
                {(f.genres?.more ?? []).map(g => (
                  <Chip key={g.tag} size="sm" color="orange" variant="outline" checked={activeGenreTags.has(g.tag)} onChange={() => toggleGenre(g.tag)}>
                    {g.display} <Text span c="dimmed" size="xs">({g.count})</Text>
                  </Chip>
                ))}
              </Group>
            </Collapse>
          </>
        )}
        <Divider my="sm" />
        <Text fw={700} mb={4}>Decades in play</Text>
        <Group gap="xs">
          {(f.decades ?? []).map(d => (
            <Chip key={d.label} size="sm" color="orange" variant="outline" checked={activeDecadeLabels.has(d.label)} onChange={() => toggleDecade(d.label)}>
              {d.label} <Text span c="dimmed" size="xs">({d.count})</Text>
            </Chip>
          ))}
        </Group>
      </Card>

      {/* ── Three-section accordion ──────────────────────────────────────────────────
          Section 0: TV       — Marathons + Genre blocks
                                (Step 5 will insert Networks + Classic blocks here)
          Section 1: Movies   — Genre×decade, sub-genres, broad genres, Entities
          Section 2: TV+Movies — Mixed-genre channels from tv_movie_genres
                                (Step 6 will insert Franchises here)
          One section open at a time; "Done — continue" in each footer opens the next.
      ─────────────────────────────────────────────────────────────────────────── */}

      {/* ── SECTION 0: TV ─────────────────────────────────────────────────────── */}
      <AccordionSection
        index={0} openSection={openSection} onToggle={toggleSection} onNext={openNext}
        title="TV"
        selCount={countSel([
          ...(f.marathons ?? []).map(m => cid.marathon(m.title)),
          ...(f.tv_genres ?? []).map(t => cid.tv(t.genre)),
          ...(f.networks ?? []).map(n => cid.network(n.value)),
          ...programmingBlocks.map(b => cid.progblock(b.name)),
        ])}
      >
        <Stack gap="sm">
          {(f.marathons?.length ?? 0) > 0 && (() => {
            const items: AddItem[] = f.marathons!.map(m => ({ id: cid.marathon(m.title), spec: { kind: 'marathon' as CandidateKind, value: m.title, name: `${m.title} Marathon` } }));
            return (
              <CollapsibleSection title="Marathons — one channel per show" count={f.marathons!.length}
                selectedCount={countSel(items.map(i => i.id))} addItems={items} onAdd={addMany} onDeselect={() => removeMany(items.map(i => i.id))}>
                {(q) => {
                  const pairs = f.marathons!.map((m, i) => ({ m, item: items[i] }));
                  const filtered = !q ? pairs : pairs.filter(({ m }) => m.title.toLowerCase().includes(q.toLowerCase()));
                  return filtered.map(({ m, item }) => (
                    <CandRow key={item.id} id={item.id} count={m.episodes} label={m.title} checked={isSel(item.id)}
                      onToggle={() => toggleSel(item.id, item.spec)} />
                  ));
                }}
              </CollapsibleSection>
            );
          })()}
          {(f.tv_genres?.length ?? 0) > 0 && (() => {
            const items: AddItem[] = f.tv_genres!.map(t => ({ id: cid.tv(t.genre), spec: { kind: 'tv_genre' as CandidateKind, genre: t.genre, name: `${t.genre} TV` } }));
            return (
              <CollapsibleSection title="Genre blocks — themed multi-show" count={f.tv_genres!.length}
                selectedCount={countSel(items.map(i => i.id))} addItems={items} onAdd={addMany} onDeselect={() => removeMany(items.map(i => i.id))}>
                {(q) => {
                  const pairs = f.tv_genres!.map((t, i) => ({ t, item: items[i] }));
                  const filtered = !q ? pairs : pairs.filter(({ t }) => t.genre.toLowerCase().includes(q.toLowerCase()));
                  return filtered.map(({ t, item }) => (
                    <CandRow key={item.id} id={item.id} count={t.count} label={`${t.genre} TV`} checked={isSel(item.id)}
                      onToggle={() => toggleSel(item.id, item.spec)} />
                  ));
                }}
              </CollapsibleSection>
            );
          })()}
          {tvmazeScanRunning && (
            <Text size="xs" c="dimmed" fs="italic">
              Scanning networks… {tvmazeScanScanned} / {tvmazeScanTotal}
            </Text>
          )}
          {!tvmazeScanRunning && (f.networks?.length ?? 0) > 0 && (() => {
            const netItems: AddItem[] = f.networks!.map(n => ({
              id: cid.network(n.value),
              spec: { kind: 'network' as CandidateKind, value: n.value, name: n.value },
            }));
            return (
              <CollapsibleSection
                title="Networks"
                count={f.networks!.length}
                selectedCount={countSel(netItems.map(i => i.id))}
                addItems={netItems}
                onAdd={addMany}
                onDeselect={() => removeMany(netItems.map(i => i.id))}
              >
                {(q) => {
                  const pairs = f.networks!.map((n, i) => ({ n, item: netItems[i] }));
                  const filtered = !q ? pairs : pairs.filter(({ n }) => n.value.toLowerCase().includes(q.toLowerCase()));
                  return filtered.map(({ n, item }) => (
                    <CandRow
                      key={item.id}
                      id={item.id}
                      count={n.count}
                      label={n.value}
                      checked={isSel(item.id)}
                      onToggle={() => toggleSel(item.id, item.spec)}
                    />
                  ));
                }}
              </CollapsibleSection>
            );
          })()}
          {programmingBlocks.length > 0 && (() => {
            const items: AddItem[] = programmingBlocks.map(b => ({
              id: cid.progblock(b.name),
              spec: {
                kind: 'programming_block' as CandidateKind,
                name: b.name,
                titles: b.present_shows,
              },
            }));
            return (
              <CollapsibleSection
                title="Classic TV Blocks"
                count={programmingBlocks.length}
                selectedCount={countSel(items.map(i => i.id))}
                addItems={items}
                onAdd={addMany}
                onDeselect={() => removeMany(items.map(i => i.id))}
              >
                {(q) => {
                  const pairs = programmingBlocks.map((b, i) => ({ b, item: items[i] }));
                  const filtered = !q ? pairs : pairs.filter(({ b }) => b.name.toLowerCase().includes(q.toLowerCase()));
                  return filtered.map(({ b, item }) => (
                    <CandRow
                      key={item.id}
                      id={item.id}
                      count={b.present_count}
                      label={`${b.name} — ${b.present_count} of ${b.shows.length} shows  (${b.network}, ${b.era})`}
                      checked={isSel(item.id)}
                      onToggle={() => toggleSel(item.id, item.spec)}
                    />
                  ));
                }}
              </CollapsibleSection>
            );
          })()}
          {(f.marathons?.length ?? 0) === 0 && (f.tv_genres?.length ?? 0) === 0 &&
           (f.networks?.length ?? 0) === 0 && programmingBlocks.length === 0 && !tvmazeScanRunning && (
            // Three genuinely different situations that all used to render the same
            // "run Export" line — misleading for anyone who HAS exported.
            (f.tv_shows ?? 0) === 0 ? (
              <Text size="sm" c="dimmed">
                No TV shows found in your library, so there are no TV channels to build.
                Everything you need is in the Movies section below.
              </Text>
            ) : (
              <Text size="sm" c="dimmed">
                Found {f.tv_shows} TV {f.tv_shows === 1 ? 'show' : 'shows'}, but none qualify yet:
                marathons need 50+ episodes, and genre blocks, networks and classic blocks each
                need at least 3 matching shows.
              </Text>
            )
          )}
        </Stack>
      </AccordionSection>

      {/* ── SECTION 1: Movies ─────────────────────────────────────────────────── */}
      <AccordionSection
        index={1} openSection={openSection} onToggle={toggleSection} onNext={openNext}
        title="Movies"
        hint={aiExtras && activeGenreTags.size > 0 ? '✨ tap the sparkle on a checked genre/decade pick to let AI split it by tone' : undefined}
        selCount={countSel([
          ...(f.genres?.canonical ?? []).filter(g => activeGenreTags.has(g.tag)).map(g => cid.genre(g.tag)),
          ...(f.genres?.more ?? []).filter(g => activeGenreTags.has(g.tag)).map(g => cid.genre(g.tag)),
          ...(f.genre_decade ?? []).map(c => cid.gd(c.genre, c.decade_start)),
          ...subGenres.map(x => cid.blend(x.blend.genres[0], x.blend.genres[1])),
          ...(f.studios ?? []).map(s => cid.studio(s.value)),
          ...(f.directors ?? []).map(d => cid.director(d.value)),
          ...(f.actors ?? []).map(a => cid.actor(a.value)),
          ...(f.themes ?? []).map(t => cid.theme(t.name)),
          ...(f.countries ?? []).map(c => cid.country(c.value)),
          ...(f.moods ?? []).map(m => cid.mood(m.value)),
          ...(f.styles ?? []).map(s => cid.style(s.value)),
        ])}
      >
        {activeGenreTags.size === 0 && (f.themes?.length ?? 0) === 0 && !tmdbScanRunning
          && (f.countries?.length ?? 0) === 0 && (f.moods?.length ?? 0) === 0 && (f.styles?.length ?? 0) === 0 ? (
          <Text size="sm" c="dimmed">Pick some genres above to see movie channel candidates.</Text>
        ) : (
          <Stack gap="sm">
            {(f.decades ?? []).filter(d => activeDecadeLabels.has(d.label) && genreDecadeByDecade[d.label]?.length).map(d => {
              const cells = genreDecadeByDecade[d.label];
              const items: AddItem[] = cells.map(c => ({ id: cid.gd(c.genre, c.decade_start), spec: { kind: 'genre_decade' as CandidateKind, genre: c.genre, decade_start: c.decade_start, name: gdName(c.decade_label, c.display) } }));
              return (
                <CollapsibleSection key={d.label} title={d.label} count={cells.length}
                  selectedCount={countSel(items.map(i => i.id))} addItems={items} onAdd={addMany} onDeselect={() => removeMany(items.map(i => i.id))}>
                  {(q) => {
                    const pairs = cells.map((c, i) => ({ c, item: items[i] }));
                    const filtered = !q ? pairs : pairs.filter(({ c }) => c.display.toLowerCase().includes(q.toLowerCase()));
                    return filtered.map(({ c, item }) => (
                      <CandRow key={item.id} id={item.id} count={c.count} label={gdName(c.decade_label, c.display)} checked={isSel(item.id)}
                        onToggle={() => toggleSel(item.id, item.spec)}
                        curatable={aiExtras} curate={isCurate(item.id)} onCurate={() => toggleCurate(item.id)} />
                    ));
                  }}
                </CollapsibleSection>
              );
            })}

            {subGenres.length > 0 && (() => {
              const items: AddItem[] = subGenres.map(x => ({ id: cid.blend(x.blend.genres[0], x.blend.genres[1]), spec: { kind: 'blend' as CandidateKind, genres: x.blend.genres, name: x.s.name } }));
              return (
                <CollapsibleSection title="Sub-genres" count={subGenres.length}
                  selectedCount={countSel(items.map(i => i.id))} addItems={items} onAdd={addMany} onDeselect={() => removeMany(items.map(i => i.id))}>
                  {(q) => {
                    const pairs = subGenres.map((x, i) => ({ x, item: items[i] }));
                    const filtered = !q ? pairs : pairs.filter(({ x }) => x.s.name.toLowerCase().includes(q.toLowerCase()));
                    return filtered.map(({ x, item }) => (
                      <CandRow key={item.id} id={item.id} count={x.blend.count} label={x.s.name} checked={isSel(item.id)}
                        onToggle={() => toggleSel(item.id, item.spec)} />
                    ));
                  }}
                </CollapsibleSection>
              );
            })()}

            {broadCands.length > 0 && (() => {
              const items: AddItem[] = broadCands.map(g => ({ id: cid.genre(g.tag), spec: { kind: 'genre' as CandidateKind, genre: g.tag, name: `${g.display} Movies` } }));
              return (
                <CollapsibleSection title="Broad genres" count={broadCands.length}
                  selectedCount={countSel(items.map(i => i.id))} addItems={items} onAdd={addMany} onDeselect={() => removeMany(items.map(i => i.id))}>
                  {(q) => {
                    const pairs = broadCands.map((g, i) => ({ g, item: items[i] }));
                    const filtered = !q ? pairs : pairs.filter(({ g }) => g.display.toLowerCase().includes(q.toLowerCase()));
                    return filtered.map(({ g, item }) => (
                      <CandRow key={item.id} id={item.id} count={g.count} label={`${g.display} Movies`} checked={isSel(item.id)}
                        onToggle={() => toggleSel(item.id, item.spec)}
                        curatable={aiExtras} curate={isCurate(item.id)} onCurate={() => toggleCurate(item.id)} />
                    ));
                  }}
                </CollapsibleSection>
              );
            })()}

            {((f.studios?.length ?? 0) > 0 || (f.directors?.length ?? 0) > 0 || (f.actors?.length ?? 0) > 0) && (
              <>
                <Divider label="Studios, directors &amp; actors" labelPosition="left" />
                {(f.studios?.length ?? 0) > 0 && <EntitySection title="Studios" kind="studio" items={f.studios!} makeId={cid.studio} makeName={(v) => v} isSel={isSel} onToggle={toggleSel} onAddMany={addMany} onDeselect={() => removeMany(f.studios!.map(i => cid.studio(i.value)))} />}
                {(f.directors?.length ?? 0) > 0 && <EntitySection title="Directors" kind="director" items={f.directors!} makeId={cid.director} makeName={(v) => `Directed by ${v}`} isSel={isSel} onToggle={toggleSel} onAddMany={addMany} onDeselect={() => removeMany(f.directors!.map(i => cid.director(i.value)))} />}
                {(f.actors?.length ?? 0) > 0 && <EntitySection title="Actors" kind="actor" items={f.actors!} makeId={cid.actor} makeName={(v) => `${v} Movies`} isSel={isSel} onToggle={toggleSel} onAddMany={addMany} onDeselect={() => removeMany(f.actors!.map(i => cid.actor(i.value)))} />}
              </>
            )}

            {/* ── Themed channels — from TMDB keyword catalog (F9 enrichment cache) ── */}
            {(tmdbScanRunning || (f.themes?.length ?? 0) > 0) && (
              <>
                <Divider label="Themed" labelPosition="left" />
                {tmdbScanRunning ? (
                  <Text size="xs" c="dimmed">Scanning TMDB for themes…</Text>
                ) : (() => {
                  const themes = f.themes as ThemeFacet[];
                  const items: AddItem[] = themes.map(t => ({
                    id: cid.theme(t.name),
                    spec: { kind: 'theme' as CandidateKind, name: t.name, titles: t.titles },
                  }));
                  return (
                    <CollapsibleSection
                      title="Themed channels"
                      count={themes.length}
                      selectedCount={countSel(items.map(i => i.id))}
                      addItems={items}
                      onAdd={addMany}
                      onDeselect={() => removeMany(items.map(i => i.id))}
                    >
                      {(q) => {
                        const pairs = themes.map((t, i) => ({ t, item: items[i] }));
                        const filtered = !q ? pairs : pairs.filter(({ t }) => t.name.toLowerCase().includes(q.toLowerCase()));
                        return filtered.map(({ t, item }) => (
                          <CandRow
                            key={item.id}
                            id={item.id}
                            count={t.count}
                            label={t.name}
                            checked={isSel(item.id)}
                            onToggle={() => toggleSel(item.id, item.spec)}
                          />
                        ));
                      }}
                    </CollapsibleSection>
                  );
                })()}
              </>
            )}

            {/* ── Countries / Moods / Vibes — from Plex tag columns (F12) ── */}
            {((f.countries?.length ?? 0) > 0 || (f.moods?.length ?? 0) > 0 || (f.styles?.length ?? 0) > 0) && (
              <>
                <Divider label="Countries &amp; Vibes" labelPosition="left" />
                {(f.countries?.length ?? 0) > 0 && (
                  <EntitySection
                    title="Countries"
                    kind="country"
                    items={f.countries!}
                    makeId={cid.country}
                    makeName={(v) => `${v} Cinema`}
                    isSel={isSel}
                    onToggle={toggleSel}
                    onAddMany={addMany}
                    onDeselect={() => removeMany(f.countries!.map(i => cid.country(i.value)))}
                  />
                )}
                {(f.moods?.length ?? 0) > 0 && (
                  <EntitySection
                    title="Moods / Vibes"
                    kind="mood"
                    items={f.moods!}
                    makeId={cid.mood}
                    makeName={(v) => v}
                    isSel={isSel}
                    onToggle={toggleSel}
                    onAddMany={addMany}
                    onDeselect={() => removeMany(f.moods!.map(i => cid.mood(i.value)))}
                  />
                )}
                {(f.styles?.length ?? 0) > 0 && (
                  <EntitySection
                    title="Styles"
                    kind="style"
                    items={f.styles!}
                    makeId={cid.style}
                    makeName={(v) => v}
                    isSel={isSel}
                    onToggle={toggleSel}
                    onAddMany={addMany}
                    onDeselect={() => removeMany(f.styles!.map(i => cid.style(i.value)))}
                  />
                )}
              </>
            )}
          </Stack>
        )}
      </AccordionSection>

      {/* ── SECTION 2: TV + Movies ────────────────────────────────────────────── */}
      <AccordionSection
        index={2} openSection={openSection} onToggle={toggleSection} onNext={openNext}
        title="TV + Movies"
        selCount={countSel([
          ...(f.tv_movie_genres ?? []).map(x => cid.tvmix(x.genre)),
          ...franchises.map(fr => cid.franchise(fr.name)),
        ])}
        isLast
      >
        <Stack gap="sm">
          {(f.tv_movie_genres?.length ?? 0) > 0 ? (() => {
            const items: AddItem[] = (f.tv_movie_genres as TvMovieGenreFacet[]).map(x => ({
              id: cid.tvmix(x.genre),
              spec: { kind: 'tv_movie_mix' as CandidateKind, genre: x.genre, name: x.genre },
            }));
            return (
              <CollapsibleSection title="Mixed-genre channels" count={f.tv_movie_genres!.length}
                selectedCount={countSel(items.map(i => i.id))} addItems={items} onAdd={addMany} onDeselect={() => removeMany(items.map(i => i.id))}>
                {(q) => {
                  const pairs = (f.tv_movie_genres as TvMovieGenreFacet[]).map((x, i) => ({ x, item: items[i] }));
                  const filtered = !q ? pairs : pairs.filter(({ x }) => x.genre.toLowerCase().includes(q.toLowerCase()));
                  return filtered.map(({ x, item }) => (
                    <CandRow key={item.id} id={item.id}
                      count={x.tv_count + x.movie_count}
                      label={`${x.genre} — ${x.tv_count} episodes + ${x.movie_count} films`}
                      checked={isSel(item.id)}
                      onToggle={() => toggleSel(item.id, item.spec)} />
                  ));
                }}
              </CollapsibleSection>
            );
          })() : (
            <Text size="sm" c="dimmed">No genres appear in both your movie and TV libraries above the threshold.</Text>
          )}
          {/* ── Franchises ─────────────────────────────────────────────────── */}
          {tmdbScanRunning ? (
            <Card withBorder p="sm">
              <Stack gap={4}>
                <Group gap="sm">
                  <Loader size="xs" color="orange" />
                  <Text size="sm" c="dimmed">
                    Scanning TMDB… {tmdbScanScanned} / {tmdbScanTotal || '?'}
                  </Text>
                </Group>
                {tmdbScanTotal > 0 && (
                  <Box
                    style={{
                      height: 6, borderRadius: 3, background: 'var(--border-subtle)',
                      overflow: 'hidden',
                    }}
                  >
                    <Box
                      style={{
                        height: '100%',
                        width: `${Math.round((tmdbScanScanned / tmdbScanTotal) * 100)}%`,
                        background: 'var(--mantine-color-orange-5)',
                        transition: 'width 0.4s ease',
                      }}
                    />
                  </Box>
                )}
              </Stack>
            </Card>
          ) : franchises.length > 0 ? (() => {
            const franchiseAddItems: AddItem[] = franchises.map(fr => ({
              id: cid.franchise(fr.name),
              spec: { kind: 'franchise' as CandidateKind, name: fr.name, titles: fr.members.map(m => m.title) },
            }));
            return (
              <CollapsibleSection
                title="Franchises"
                count={franchises.length}
                selectedCount={countSel(franchiseAddItems.map(i => i.id))}
                addItems={franchiseAddItems}
                onAdd={(items) => {
                  // When bulk-adding franchises, also clear any member overrides so all are checked.
                  const nextOverrides = { ...franchiseMemberOverrides };
                  items.forEach(({ spec }) => { if (spec.name) delete nextOverrides[spec.name]; });
                  setFranchiseMemberOverrides(nextOverrides);
                  addMany(items);
                }}
                onDeselect={() => removeMany(franchiseAddItems.map(i => i.id))}
              >
                {(q) => {
                  const filtered = !q ? franchises : franchises.filter(fr => fr.name.toLowerCase().includes(q.toLowerCase()));
                  return (
                    <Stack gap="xs" mt="xs">
                      {filtered.map((fr) => (
                        <FranchiseCard
                          key={fr.name}
                          franchise={fr}
                          isSelected={isSel(cid.franchise(fr.name))}
                          checkedTitles={franchiseCheckedTitles(fr)}
                          live={!!planner.selected[cid.franchise(fr.name)]?.live}
                          onToggle={() => toggleFranchise(fr)}
                          onToggleMember={(title) => toggleFranchiseMember(fr, title)}
                          onSetLive={(live) => setFranchiseLive(fr, live)}
                        />
                      ))}
                    </Stack>
                  );
                }}
              </CollapsibleSection>
            );
          })() : franchisesFetched && !tmdbScanRunning && franchises.length === 0 ? (
            <Text size="sm" c="dimmed">
              No franchises found. Add a TMDB API key in Settings to enable TMDB franchise detection.
            </Text>
          ) : null}
        </Stack>
      </AccordionSection>

      {/* Build bar — reflects selections across all three sections */}
      <Card withBorder p="md">
        <Group justify="space-between">
          <Box>
            <Text size="sm" fw={600}>{exactSpecs.length} channel{exactSpecs.length !== 1 ? 's' : ''} to build · start at #{setup.start}</Text>
            {curateCount > 0 && <Text size="xs" c="grape.4">+ {curateCount} pool{curateCount !== 1 ? 's' : ''} for AI to split by tone</Text>}
          </Box>
          <Group gap="xs">
            <Button variant="subtle" size="xs" color="red" onClick={openReset}>Reset</Button>
            <Button color="orange" leftSection={<IconWand size={15} />} disabled={selectedCount === 0 && !aiExtras} loading={building} onClick={build}>
              {exactSpecs.length === 0 ? 'Continue to AI' : `Build ${exactSpecs.length} Channel${exactSpecs.length !== 1 ? 's' : ''}`}
            </Button>
          </Group>
        </Group>
      </Card>
      <Modal opened={resetOpen} onClose={closeReset} title="Reset planner?" size="sm" centered>
        <Text size="sm" mb="lg">This will clear all picks, genres, decades, and saved state.</Text>
        <Group justify="flex-end" gap="xs">
          <Button variant="subtle" color="gray" onClick={closeReset}>Cancel</Button>
          <Button color="red" onClick={doReset}>Reset</Button>
        </Group>
      </Modal>
    </Stack>
  );
}

// Human description of a curate pool, handed to the AI to split by tone.
function curatePoolDescription(spec: CandidateSpec): string {
  if (spec.kind === 'genre_decade' && spec.decade_start) {
    return `${spec.name} — "${spec.genre}"-tagged movies from ${spec.decade_start}–${spec.decade_start + 9}`;
  }
  return `${spec.name} — all "${spec.genre}"-tagged movies`;
}

// ── AI Extras — discover additional channels, merged on top ──────────────────────

function DiscoverStep({ server, discover, curatePools, onDone }: { server: string; discover: boolean; curatePools: string[]; onDone: () => void }) {
  const [prompt, setPrompt] = useState('');
  const [csvInfo, setCsvInfo] = useState<any>(null);
  const [existingCount, setExistingCount] = useState(0);
  const [pasteText, setPasteText] = useState('');
  const [validating, setValidating] = useState(false);
  const [result, setResult] = useState<ValidateResult | null>(null);
  const [refused, setRefused] = useState<string | null>(null);

  useEffect(() => {
    api.getCsvInfo().then(setCsvInfo).catch(() => {});
    api.getDiscoverPrompt(discover, curatePools).then(p => { setPrompt(p.content); setExistingCount(p.existing_count); }).catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function copyPrompt() {
    await copyText(prompt, 'Prompt copied');
  }
  async function merge(send: () => Promise<ValidateResult>) {
    setValidating(true); setRefused(null);
    try { setResult(await send()); } catch (e: any) { setResult(null); setRefused(e.message); } finally { setValidating(false); }
  }
  async function validatePaste() {
    if (pasteText.trim()) await merge(() => api.validateText(pasteText, true, server));
  }
  async function handleFileDrop(files: File[]) {
    await merge(() => api.validateFile(files[0], true, server));
  }

  function Step({ n, children }: { n: number; children: React.ReactNode }) {
    return (
      <Group gap="sm" wrap="nowrap" align="flex-start">
        <ThemeIcon color="grape" variant="light" radius="xl" size="md" style={{ flexShrink: 0 }}>
          <Text size="xs" fw={700}>{n}</Text>
        </ThemeIcon>
        <Box style={{ flex: 1, minWidth: 0 }}>{children}</Box>
      </Group>
    );
  }

  return (
    <Stack gap="lg">
      <Alert color="grape" variant="light" icon={<IconRobot size={16} />}>
        You've built {existingCount} channel{existingCount !== 1 ? 's' : ''} deterministically. This prompt asks an AI to{' '}
        {curatePools.length > 0 && <b>split your {curatePools.length} flagged pool{curatePools.length !== 1 ? 's' : ''} by tone</b>}
        {curatePools.length > 0 && discover && ' and '}
        {discover && <b>discover extra themed channels your filters miss</b>}
        {!discover && curatePools.length === 0 && 'add channels'}. Paste its answer back and it merges on top. Skip anytime.
      </Alert>

      <Card withBorder p="lg">
        <Stack gap="lg">
          <Step n={1}>
            <Group justify="space-between" wrap="nowrap">
              <Text size="sm" fw={600}>Copy the prompt</Text>
              <Button size="xs" variant="light" color="grape" leftSection={<IconCopy size={13} />} onClick={copyPrompt} disabled={!prompt}>Copy</Button>
            </Group>
            <ScrollArea h={160} mt="xs" style={{ backgroundColor: '#0d0e0f', borderRadius: 4, border: '1px solid var(--border-subtle)' }}>
              <Box p="sm"><Text size="xs" style={{ fontFamily: 'ui-monospace, monospace', whiteSpace: 'pre-wrap', color: '#d4d4d4' }}>{prompt || 'Building prompt…'}</Text></Box>
            </ScrollArea>
          </Step>

          <Step n={2}>
            <Text size="sm" fw={600} mb={4}>Open your AI chat</Text>
            <Group gap="xs">
              <Button component="a" href="https://chatgpt.com" target="_blank" rel="noreferrer" size="xs" variant="default" rightSection={<IconExternalLink size={12} />}>ChatGPT</Button>
              <Button component="a" href="https://claude.ai" target="_blank" rel="noreferrer" size="xs" variant="default" rightSection={<IconExternalLink size={12} />}>Claude</Button>
              <Button component="a" href="https://gemini.google.com" target="_blank" rel="noreferrer" size="xs" variant="default" rightSection={<IconExternalLink size={12} />}>Gemini</Button>
            </Group>
          </Step>

          <Step n={3}>
            <Text size="sm" fw={600} mb={4}>Paste the prompt, then attach your library file</Text>
            {csvInfo?.exists ? (
              <Button component="a" href="/api/pipeline/csv" download="plex_library.csv" leftSection={<IconDownload size={14} />} color="grape" variant="light" size="xs">
                Download plex_library.csv ({csvInfo.rows?.toLocaleString()} titles)
              </Button>
            ) : (
              <Alert color="yellow" variant="light" icon={<IconAlertCircle size={14} />}>Run Export first to generate the library file.</Alert>
            )}
          </Step>

          <Step n={4}>
            <Text size="sm" fw={600}>Copy the AI's channel list — the JSON only</Text>
            <Text size="xs" c="dimmed">Just the channel lines (one <Code>{'{"number": …}'}</Code> per line). Skip any intro or commentary.</Text>
          </Step>

          <Step n={5}>
            <Text size="sm" fw={600} mb="xs">Paste it back — it merges on top</Text>
            {!result?.ok ? (
              <Stack gap="sm">
                <Textarea placeholder="Paste only the JSON channel lines here…" minRows={5} autosize maxRows={12}
                  value={pasteText} onChange={(e) => { setPasteText(e.currentTarget.value); setResult(null); }}
                  styles={{ input: { fontFamily: 'ui-monospace, monospace', fontSize: 12 } }} />
                <Text size="xs" c="dimmed" ta="center">— or —</Text>
                <Dropzone onDrop={handleFileDrop} accept={{ 'application/json': ['.json'], 'text/plain': ['.jsonl', '.txt'] }}
                  maxFiles={1} loading={validating} styles={{ root: { borderColor: 'var(--border-subtle)' } }}>
                  <Group justify="center" gap="sm" py="sm"><IconUpload size={18} color="var(--mantine-color-dimmed)" /><Text size="sm" c="dimmed">Drop the saved .json / .jsonl file here</Text></Group>
                </Dropzone>
                {refused && <Alert color="red" icon={<IconX size={16} />} variant="light">Not merged — {refused}</Alert>}
                {result && !result.ok && <Alert color="red" icon={<IconX size={16} />} variant="light">Invalid — {result.error}</Alert>}
                {pasteText && !result && <Button color="grape" onClick={validatePaste} loading={validating} style={{ alignSelf: 'flex-start' }}>Merge channels</Button>}
              </Stack>
            ) : (
              <Text size="sm" c="green.4">
                ✓ {result.added ?? 0} channel{(result.added ?? 0) !== 1 ? 's' : ''} merged in.
                {(result.skipped_dupes ?? 0) > 0 && <Text span c="yellow.5"> {result.skipped_dupes} skipped as duplicate{result.skipped_dupes !== 1 ? 's' : ''}.</Text>}
              </Text>
            )}
          </Step>
        </Stack>
      </Card>

      <Group>
        {result?.ok ? (
          <Button color="grape" rightSection={<IconArrowRight size={15} />} onClick={onDone}>
            Continue ({result.count} channels total)
          </Button>
        ) : (
          <Button variant="subtle" color="gray" onClick={onDone}>Skip — deploy what I built</Button>
        )}
      </Group>
    </Stack>
  );
}

// ── Collections step ───────────────────────────────────────────────────────────

type CollectionSel = { id: string; name: string; channel_number: number; include: boolean };

function CollectionsStep({ server, start, onDone }: { server: string; start: number; onDone: () => void }) {
  const [collections, setCollections] = useState<PlexCollection[]>([]);
  const [selections, setSelections] = useState<CollectionSel[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [applying, setApplying] = useState(false);

  useEffect(() => {
    Promise.all([
      // Read the in-progress DRAFT (compose + AI extras), not the deployed /channels —
      // otherwise the base lands above the stale deployed max and apply_collections
      // clobbers the AI channels that were merged in above it.
      api.getDraft(server).catch(() => ({ channels: [] as { number: number }[] })),
      api.getCollections(),
    ])
      .then(([chFile, cols]) => {
        // Append collections ABOVE the current lineup so they never collide with the
        // channels just composed (plus any AI extras merged on top). apply_collections
        // keeps everything below the lowest collection number, so a base above the max
        // preserves the whole built lineup.
        const maxNum = (chFile.channels ?? []).reduce((m: number, c: { number: number }) => Math.max(m, c.number ?? 0), 0);
        const base = Math.max(start, Math.ceil((maxNum + 1) / 10) * 10);
        setCollections(cols);
        setSelections(cols.map((c, i) => ({ id: c.id, name: c.name, channel_number: base + i, include: true })));
      })
      .catch(err => setError(err.message))
      .finally(() => setLoading(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  function updateSel(idx: number, patch: Partial<CollectionSel>) {
    setSelections(prev => prev.map((s, i) => i === idx ? { ...s, ...patch } : s));
  }

  async function apply() {
    setApplying(true);
    try {
      const payload: CollectionSelection[] = selections.map(s => ({ name: s.name, channel_number: s.channel_number, include: s.include }));
      const r = await api.applyCollections(payload, server);
      const replaced = r.replaced ? `. This replaces the ${r.replaced} lineup that was waiting to be deployed.` : '';
      notifications.show({ message: `${r.added} collection${r.added !== 1 ? 's' : ''} added${replaced}`, color: 'green', icon: <IconCheck size={14} /> });
      onDone();
    } catch (e: any) { setError(e.message); } finally { setApplying(false); }
  }

  if (loading) return <Center py="xl"><Stack align="center" gap="sm"><Loader color="orange" /><Text size="sm" c="dimmed">Fetching collections…</Text></Stack></Center>;
  if (error) return <Alert color="red" icon={<IconX size={16} />} variant="light">{error}<Button variant="subtle" size="xs" mt="xs" onClick={onDone}>Skip Collections</Button></Alert>;
  if (collections.length === 0) return (
    <Stack gap="md">
      <Alert color="yellow" icon={<IconAlertCircle size={16} />} variant="light">No collections found in your Plex library.</Alert>
      <Button variant="subtle" color="gray" onClick={onDone}>Continue</Button>
    </Stack>
  );

  const includedCount = selections.filter(s => s.include).length;

  return (
    <Stack gap="md">
      <Group justify="space-between" wrap="nowrap">
        <Text size="sm" c="dimmed">{collections.length} collections — select which to include.</Text>
        <Group gap="xs" wrap="nowrap" style={{ flexShrink: 0 }}>
          <Button size="xs" variant="subtle" onClick={() => setSelections(s => s.map(x => ({ ...x, include: true })))}>All</Button>
          <Button size="xs" variant="subtle" onClick={() => setSelections(s => s.map(x => ({ ...x, include: false })))}>None</Button>
          <Button size="sm" color="orange" onClick={apply} loading={applying} disabled={includedCount === 0} rightSection={<IconArrowRight size={13} />}>Add {includedCount}</Button>
          <Button variant="subtle" color="gray" size="sm" onClick={onDone}>Skip</Button>
        </Group>
      </Group>

      <Stack gap={0} style={{ border: '1px solid var(--border-subtle)', borderRadius: 8, overflow: 'hidden' }}>
        {collections.map((col, idx) => {
          const sel = selections[idx];
          if (!sel) return null;
          return (
            <Group key={col.id} gap="sm" wrap="nowrap" px="md" py={6}
              style={{ borderBottom: idx < collections.length - 1 ? '1px solid var(--border-subtle)' : undefined, opacity: sel.include ? 1 : 0.4 }}>
              <Checkbox checked={sel.include} onChange={(e) => updateSel(idx, { include: e.currentTarget.checked })} style={{ flexShrink: 0 }} />
              <Image src={`/api/pipeline/collections/${col.id}/poster`} w={28} h={42} radius="sm" fit="cover" style={{ flexShrink: 0 }}
                fallbackSrc="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='28' height='42'%3E%3Crect width='28' height='42' fill='%23333'/%3E%3C/svg%3E" />
              <NumberInput value={sel.channel_number}
                onChange={(v) => { const n = typeof v === 'number' ? v : parseInt(String(v)); if (!isNaN(n)) updateSel(idx, { channel_number: n }); }}
                min={1} max={999} size="xs" w={68} disabled={!sel.include} styles={{ input: { textAlign: 'center', paddingInline: 4 } }} />
              <Box style={{ flex: 1, minWidth: 0 }}>
                <Text fw={600} size="sm" lineClamp={1}>{col.name}</Text>
                <Text size="xs" c="dimmed">{col.section} · {col.count} items</Text>
              </Box>
            </Group>
          );
        })}
      </Stack>
    </Stack>
  );
}

// ── Probe parsing ────────────────────────────────────────────────────────────────

type ChannelSel = { number: number; deployNumber: number; name: string; summary: string; include: boolean };

function parseProbeChannels(lines: string[]): ChannelSel[] {
  return lines.map(line => {
    const m = line.match(/\[PROBE\] #(\d+) (.+?) \| shuffle=\w+ \| (.+)/);
    return m ? { number: parseInt(m[1]), deployNumber: parseInt(m[1]), name: m[2].trim(), summary: m[3].trim(), include: true } : null;
  }).filter(Boolean) as ChannelSel[];
}

// ── Deploy + cascade ─────────────────────────────────────────────────────────────

type CascadeStatus = 'pending' | 'running' | 'ok' | 'warn' | 'skip';

// streamPipeline, but a request that fails ends like a failed run, with the reason as its
// last line: the page must never wait for a stream that isn't coming. LOST = the connection
// dropped, so what it started may still be running.
const LOST = -2;
async function streamOrFail(...args: Parameters<typeof streamPipeline>): Promise<number> {
  try {
    return await streamPipeline(...args);
  } catch (e: any) {
    args[2]({ type: 'line', text: `! ${e?.message ?? 'Request failed'}` });
    return e instanceof ConnectionLost ? LOST : -1;
  }
}

function DeployStep({ server, setup }: { server: string; setup: SetupState }) {
  const [probeLines, setProbeLines] = useState<string[]>([]);
  const [probeDone, setProbeDone] = useState(false);
  const [probeOk, setProbeOk] = useState(false);
  const [probing, setProbing] = useState(false);
  const [channelSels, setChannelSels] = useState<ChannelSel[]>([]);

  const [phase, setPhase] = useState<'idle' | 'deploying' | 'art' | 'sync' | 'done'>('idle');
  const [deployLines, setDeployLines] = useState<string[]>([]);
  const [deployOk, setDeployOk] = useState(false);
  const [deployLost, setDeployLost] = useState(false);
  // Set when the deploy finished but these channels failed: art and sync still ran.
  const [failedChannels, setFailedChannels] = useState<FailedChannel[] | null>(null);
  const [artLines, setArtLines] = useState<string[]>([]);
  const [artStatus, setArtStatus] = useState<CascadeStatus>('pending');
  const [syncLines, setSyncLines] = useState<string[]>([]);
  const [syncStatus, setSyncStatus] = useState<CascadeStatus>('pending');
  const [showArt, setShowArt] = useState(false);
  const [showSync, setShowSync] = useState(false);

  // Preview gate: fetch the diff summary before the deploy button is shown.
  const [preview, setPreview] = useState<DeployPreviewResult | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewConfirmed, setPreviewConfirmed] = useState(false);
  // Collapsed state for long preview bucket lists.
  const [previewExpanded, setPreviewExpanded] = useState<Record<string, boolean>>({});

  const [config, setConfig] = useState<Record<string, string>>({});
  useEffect(() => { api.getConfig().then(setConfig).catch(() => {}); }, []);

  const isEditMode = setup.mode === 'edit';
  const protectedNums = setup.protectedNums;
  const effectiveProtected = new Set(protectedNums);
  const activeDeployNums = new Set(channelSels.filter(s => s.include).map(s => s.deployNumber));
  const conflictNums = new Set([...effectiveProtected].filter(n => activeDeployNums.has(n)));

  async function loadPreview() {
    setPreviewLoading(true);
    setPreviewError(null);
    setPreview(null);
    setPreviewConfirmed(false);
    setPreviewExpanded({});
    try {
      const result = await api.deployPreview(isEditMode ? 'edit' : 'nuke', server);
      setPreview(result);
    } catch (e: any) {
      setPreviewError(e?.message ?? 'Failed to load preview');
    } finally {
      setPreviewLoading(false);
    }
  }

  async function runProbe() {
    setProbeLines([]); setProbeDone(false); setChannelSels([]); setProbing(true);
    const collected: string[] = [];
    const params: Record<string, string> = { server };
    if (protectedNums.length) params.protected = protectedNums.join(',');
    const code = await streamOrFail('/pipeline/probe', params, (ev) => {
      if (ev.type === 'line') { collected.push(ev.text); setProbeLines([...collected]); }
    });
    const ok = code === 0;
    setProbeOk(ok); setProbeDone(true); setProbing(false);
    if (ok) setChannelSels(parseProbeChannels(collected));
  }

  useEffect(() => {
    if (!isEditMode) {
      // Nuke mode: probe to validate the draft before showing the deploy button.
      runProbe();
    } else {
      // Edit/surgical mode: no probe needed — surgical deploy handles all diff logic.
      setProbeDone(true); setProbeOk(true);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Load preview once the review gate is ready (after probe passes for nuke,
  // immediately for edit mode).
  useEffect(() => {
    if (probeDone && probeOk) {
      loadPreview();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [probeDone, probeOk]);

  function updateChannelSel(idx: number, patch: Partial<ChannelSel>) {
    setChannelSels(prev => prev.map((s, i) => i === idx ? { ...s, ...patch } : s));
  }

  // Render a preview bucket row: label + count badge + collapsible channel list.
  function PreviewBucket({
    label, channels, color, symbol,
  }: {
    label: string;
    channels: DeployPreviewResult[keyof DeployPreviewResult];
    color: string;
    symbol: string;
  }) {
    const key = label;
    const expanded = previewExpanded[key] ?? false;
    const COLLAPSE_AT = 8;
    const shown = expanded ? channels : channels.slice(0, COLLAPSE_AT);
    return (
      <Box>
        <Group gap="xs" mb={2}>
          <Text size="sm" fw={600} c={color}>{symbol} {channels.length} {label}</Text>
        </Group>
        {channels.length > 0 && (
          <Box pl="md">
            {shown.map((ch, i) => (
              <Text key={i} size="xs" c="dimmed">
                {ch.number !== null ? `#${ch.number} ` : ''}{ch.name}
              </Text>
            ))}
            {channels.length > COLLAPSE_AT && (
              <Button
                size="compact-xs" variant="subtle" color="gray" mt={2}
                onClick={() => setPreviewExpanded(e => ({ ...e, [key]: !expanded }))}
              >
                {expanded ? 'show less' : `show all ${channels.length}`}
              </Button>
            )}
          </Box>
        )}
      </Box>
    );
  }

  async function runCascade() {
    // 1) Deploy — Nuke uses deploy-selective (wipe+rebuild); Edit uses surgical diff.
    setPhase('deploying'); setDeployLines([]); setDeployOk(false); setFailedChannels(null);
    setArtStatus('pending'); setArtLines([]); setShowArt(false);
    setSyncStatus('pending'); setSyncLines([]); setShowSync(false);
    let failed = null as FailedChannel[] | null;
    const onDeployEvent = (ev: StreamEvent) => {
      if (ev.type === 'line') setDeployLines(l => [...l, ev.text]);
      if (ev.type === 'done' && ev.partial) failed = ev.failed ?? [];
    };
    let dcode: number;
    if (setup.mode === 'edit') {
      // Surgical deploy: create new, delete removed, update changed, leave unchanged.
      dcode = await streamOrFail('/pipeline/surgical-deploy', { server }, onDeployEvent);
    } else {
      const body = {
        selections: channelSels.map(s => ({ original_number: s.number, deploy_number: s.deployNumber, include: s.include })),
        protected_numbers: protectedNums,
        no_delete: false,
        server,
      };
      dcode = await streamOrFail('/pipeline/deploy-selective', {}, onDeployEvent, body);
    }
    const dok = dcode === 0; setDeployOk(dok); setFailedChannels(failed); setDeployLost(dcode === LOST);
    if (!dok && !failed) { setPhase('done'); return; }

    // 2) Art (optional)
    if (setup.fetchArt) {
      setPhase('art'); setArtStatus('running'); setArtLines([]);
      const acode = await streamOrFail('/pipeline/images', {}, (ev) => { if (ev.type === 'line') setArtLines(l => [...l, ev.text]); });
      setArtStatus(acode === 0 ? 'ok' : 'warn');
    } else {
      setArtStatus('skip');
    }

    // 3) Sync
    setPhase('sync'); setSyncStatus('running'); setSyncLines([]);
    const scode = await streamOrFail('/pipeline/sync', {}, (ev) => { if (ev.type === 'line') setSyncLines(l => [...l, ev.text]); });
    setSyncStatus(scode === 0 ? 'ok' : 'warn');

    setPhase('done');
  }

  const deployStats = parseRunStats(deployLines);
  const includedCount = channelSels.filter(s => s.include).length;
  const tunarrUrl = config.tunarr_url || '';
  const plexLiveTvUrl = config.plex_url ? `${config.plex_url.replace(/\/$/, '')}/web/index.html#!/settings/livetv` : '';
  const xmltvUrl = tunarrUrl ? `${tunarrUrl.replace(/\/$/, '')}/api/xmltv.xml` : '';
  const cascadeRunning = phase === 'deploying' || phase === 'art' || phase === 'sync';

  function StatusRow({ status, label, children }: { status: CascadeStatus; label: string; children?: React.ReactNode }) {
    const map: Record<CascadeStatus, { icon: React.ReactNode; color: string }> = {
      pending: { icon: <Loader size={12} />, color: 'gray' },
      running: { icon: <Loader size={12} color="orange" />, color: 'orange' },
      ok: { icon: <IconCheck size={14} />, color: 'green' },
      warn: { icon: <IconAlertCircle size={14} />, color: 'yellow' },
      skip: { icon: <IconX size={12} />, color: 'gray' },
    };
    const s = map[status];
    return (
      <Group gap="sm" wrap="nowrap">
        <ThemeIcon color={s.color} variant="light" size="sm" radius="xl" style={{ flexShrink: 0 }}>{s.icon}</ThemeIcon>
        <Text size="sm" style={{ flex: 1 }}>{label}</Text>
        {children}
      </Group>
    );
  }

  // ── Done summary ──
  if (phase === 'done') {
    const partial = failedChannels !== null;
    const cascaded = deployOk || partial;   // art and sync ran
    const syncFailed = cascaded && syncStatus === 'warn';
    return (
      <Stack gap="lg">
        <ResultsCard
          warn={!deployOk}
          title={deployOk ? `${deployStats.created ?? '?'} channels are live in Tunarr`
            : partial ? 'Deploy failed for some channels'
            : deployLost ? 'Lost the connection during the deploy' : 'Deploy failed'}
          subtitle={deployOk ? 'Here’s how it went'
            : partial ? 'The other channels are live in Tunarr. Deploy again to retry the ones that failed.'
            : deployLost ? 'The deploy may still be running. Check Channels before you try again.'
            : 'Check the output below'}
        >
          <Stack gap="sm" mb="md">
            {partial ? (
              <Box>
                <StatusRow status="warn" label="These channels couldn’t be created, updated or deleted:" />
                <Box pl={34} mt={4}>
                  {failedChannels.map((c, i) => <Text key={i} size="sm">#{c.number} {c.name}</Text>)}
                </Box>
              </Box>
            ) : <StatusRow status={deployOk ? 'ok' : 'warn'} label={
              deployStats.updated !== null
                ? `${deployStats.created ?? 0} created · ${deployStats.updated} updated · ${deployStats.deleted ?? 0} deleted`
                : `${deployStats.created ?? '—'} channels deployed${deployStats.skipped ? `, ${deployStats.skipped} skipped` : ''}`
            } />}
            {cascaded && (
              <StatusRow status={artStatus} label={
                artStatus === 'skip' ? 'Channel art — skipped'
                  : artStatus === 'ok' ? 'Channel art fetched'
                  : artStatus === 'warn' ? 'Channel art — finished with warnings'
                  : 'Channel art…'
              }>
                {(artStatus === 'ok' || artStatus === 'warn') && <Button size="compact-xs" variant="subtle" color="gray" onClick={() => setShowArt(v => !v)}>details</Button>}
              </StatusRow>
            )}
            {cascaded && syncStatus === 'ok' && <StatusRow status="ok" label={partial
              ? 'Plex sync complete — the channels that worked are in the guide'
              : 'Plex sync complete — your channels are in the guide'} />}
          </Stack>

          {cascaded && <Collapse in={showArt}><Box mb="md"><TerminalOutput lines={artLines} done success={artStatus === 'ok'} height={180} /></Box></Collapse>}

          {/* Prominent, can't-miss manual-step callout when Plex didn't auto-sync. */}
          {syncFailed && (
            <Alert color="yellow" variant="light" icon={<IconAlertCircle size={18} />} mb="md"
              title="One more step — add your channels to Plex">
              <Text size="sm" mb="xs">
                {partial ? 'The channels that worked are' : 'Your channels are'} live in <b>Tunarr</b>, but Plex couldn’t add them to its guide automatically.
                Until you do this once, the channels <b>won’t appear in Plex Live TV</b>:
              </Text>
              <Stack gap={2} mb="sm">
                <Text size="sm">1. Open <b>Plex → Settings → Live TV &amp; DVR</b></Text>
                <Text size="sm">2. Click <b>Set Up Plex DVR</b> and pick <b>Tunarr</b> as the device</Text>
                <Text size="sm">3. When it asks for a guide source (XMLTV), paste this URL:</Text>
              </Stack>
              {xmltvUrl && (
                <Group gap="xs" wrap="nowrap" mb="sm">
                  <Code style={{ flex: 1, overflowX: 'auto', whiteSpace: 'nowrap' }}>{xmltvUrl}</Code>
                  <Button size="compact-xs" variant="light" color="yellow" leftSection={<IconCopy size={12} />}
                    onClick={() => copyText(xmltvUrl, 'XMLTV URL copied')}>
                    Copy
                  </Button>
                </Group>
              )}
              <Text size="sm" mb="xs">4. Select all channels and finish the wizard.</Text>
              <Group gap="sm">
                {plexLiveTvUrl && <Button component="a" href={plexLiveTvUrl} target="_blank" rel="noreferrer" variant="light" color="grape" size="xs" leftSection={<IconExternalLink size={13} />}>Open Plex Live TV</Button>}
                <Button size="compact-xs" variant="subtle" color="gray" onClick={() => setShowSync(v => !v)}>{showSync ? 'Hide' : 'Show'} sync log</Button>
              </Group>
              <Collapse in={showSync}><Box mt="sm"><TerminalOutput lines={syncLines} done success={false} height={180} /></Box></Collapse>
            </Alert>
          )}

          {!deployOk && <Box mb="md"><TerminalOutput lines={deployLines} done={!deployLost} success={false} /></Box>}

          {cascaded && tunarrUrl && (
            <Group mb="md" gap="sm">
              <Button component="a" href={tunarrUrl} target="_blank" rel="noreferrer" variant="light" color="blue" size="sm" leftSection={<IconExternalLink size={14} />}>Open Tunarr</Button>
              {!syncFailed && plexLiveTvUrl && <Button component="a" href={plexLiveTvUrl} target="_blank" rel="noreferrer" variant="light" color="grape" size="sm" leftSection={<IconExternalLink size={14} />}>Open Plex Live TV</Button>}
            </Group>
          )}
          <Group>
            {!deployOk && <Button variant="light" color="orange" onClick={() => setPhase('idle')}>Back to review</Button>}
            <Button component="a" href="/" color="green" rightSection={<IconArrowRight size={15} />}>
              {deployOk ? 'Finish — go to Dashboard' : 'Go to Dashboard'}
            </Button>
          </Group>
        </ResultsCard>
      </Stack>
    );
  }

  // ── Edit mode (surgical diff) — no probe needed ──
  if (isEditMode) {
    return (
      <Stack gap="lg">
        <Card withBorder p="lg">
          <Text fw={700} size="lg" mb="xs">Surgical deploy</Text>
          <Text size="sm" c="dimmed" mb="md">
            Compares your new lineup to what's currently deployed. New channels are created, removed channels are deleted,
            changed channels are updated in place (preserving their Tunarr id and Plex DVR mapping), and unchanged channels are left alone.
            Live channels are always updated in place — never deleted.
          </Text>

          {/* Preview gate */}
          {!cascadeRunning && !previewConfirmed && (
            <>
              {previewLoading && (
                <Group gap="xs" mb="md">
                  <Loader size="xs" />
                  <Text size="sm" c="dimmed">Calculating diff…</Text>
                </Group>
              )}
              {previewError && (
                <Alert color="red" variant="light" icon={<IconAlertCircle size={16} />} mb="md">
                  Could not load preview: {previewError}
                  <Button size="compact-xs" variant="subtle" ml="sm" onClick={loadPreview}>Retry</Button>
                </Alert>
              )}
              {preview && !previewLoading && (
                <Stack gap="xs" mb="md">
                  <Text size="sm" fw={600}>What will happen:</Text>
                  {preview.create.length > 0 && (
                    <PreviewBucket label="new (create)" channels={preview.create} color="green" symbol="+" />
                  )}
                  {preview.update.length > 0 && (
                    <PreviewBucket label="changed (update in place)" channels={preview.update} color="blue" symbol="~" />
                  )}
                  {preview.delete.length > 0 && (
                    <PreviewBucket label="removed (delete)" channels={preview.delete} color="red" symbol="−" />
                  )}
                  {preview.unchanged.length > 0 && (
                    <PreviewBucket label="unchanged (left alone)" channels={preview.unchanged} color="dimmed" symbol="=" />
                  )}
                  {preview.foreign.length > 0 && (
                    <PreviewBucket label="not managed by Programmarr (untouched)" channels={preview.foreign} color="dimmed" symbol="·" />
                  )}
                  {preview.create.length === 0 && preview.update.length === 0 && preview.delete.length === 0 && (
                    <Text size="sm" c="dimmed">Nothing to do — lineup is already deployed.</Text>
                  )}
                  <Group gap="sm" mt="xs">
                    <Button color="orange" leftSection={<IconCheck size={15} />}
                      onClick={() => setPreviewConfirmed(true)}>
                      Confirm deploy
                    </Button>
                    <Button variant="subtle" color="gray" onClick={loadPreview}>Refresh</Button>
                  </Group>
                </Stack>
              )}
            </>
          )}

          {/* Cascade running or confirmed */}
          {(cascadeRunning || previewConfirmed) && (
            <Stack gap="xs" mb="md">
              {cascadeRunning && (
                <>
                  <StatusRow status={phase === 'deploying' ? 'running' : 'ok'} label="Applying surgical diff to Tunarr" />
                  {setup.fetchArt && <StatusRow status={phase === 'art' ? 'running' : phase === 'sync' ? 'ok' : 'pending'} label="Fetching channel art" />}
                  <StatusRow status={phase === 'sync' ? 'running' : 'pending'} label="Syncing with Plex" />
                  <TerminalOutput
                    lines={phase === 'deploying' ? deployLines : phase === 'art' ? artLines : syncLines}
                    done={false} success height={200} />
                </>
              )}
              {previewConfirmed && !cascadeRunning && (
                <Button color="orange" leftSection={<IconPlayerPlay size={15} />} onClick={runCascade}>
                  Apply Changes
                </Button>
              )}
            </Stack>
          )}
        </Card>
      </Stack>
    );
  }

  // ── Nuke mode — probe + review + deploy ──
  return (
    <Stack gap="lg">
      <Card withBorder p="lg">
        <Group justify="space-between" mb="xs">
          <Text fw={700} size="lg">Review</Text>
          {probeDone && <Button size="xs" variant="subtle" color="gray" leftSection={<IconPlayerPlay size={13} />} onClick={runProbe} loading={probing}>Re-check</Button>}
        </Group>
        <Text size="sm" c="dimmed" mb="md">
          We verified every title in your lineup exists in your library — no changes have been made yet.
          {protectedNums.length > 0 && <Text span c="blue"> {protectedNums.length} existing channel{protectedNums.length !== 1 ? 's' : ''} will be kept.</Text>}
        </Text>

        {probing && <TerminalOutput lines={probeLines} done={false} success={false} />}

        {probeDone && !probeOk && <Alert color="red" variant="light" icon={<IconX size={16} />}>{probeLines.length === 1 && probeLines[0].startsWith('! ')
          ? probeLines[0].slice(2)      // refused before it ran: the reason says what to do
          : 'Probe reported errors — review the output and fix channels.json.'}<Box mt="sm"><TerminalOutput lines={probeLines} done success={false} /></Box></Alert>}

        {probeDone && probeOk && channelSels.length > 0 && (
          <>
            <Group justify="space-between" mb="xs">
              <Text size="sm" fw={600}>{channelSels.length} channels to deploy</Text>
              <Group gap={4}>
                <Button size="xs" variant="subtle" py={2} onClick={() => setChannelSels(s => s.map(x => ({ ...x, include: true })))}>All</Button>
                <Button size="xs" variant="subtle" py={2} onClick={() => setChannelSels(s => s.map(x => ({ ...x, include: false })))}>None</Button>
              </Group>
            </Group>
            <ScrollArea.Autosize mah={320} style={{ border: '1px solid var(--border-subtle)', borderRadius: 4 }}>
              <Stack gap={0}>
                {channelSels.map((sel, idx) => {
                  const hasConflict = sel.include && effectiveProtected.has(sel.deployNumber);
                  return (
                    <Group key={sel.number} gap="xs" wrap="nowrap" py={5} px={6}
                      style={{ borderBottom: '1px solid var(--border-subtle)', opacity: sel.include ? 1 : 0.4, backgroundColor: hasConflict ? 'var(--mantine-color-red-9)' : undefined }}>
                      <Checkbox size="xs" checked={sel.include} onChange={(e) => updateChannelSel(idx, { include: e.currentTarget.checked })} style={{ flexShrink: 0 }} />
                      <NumberInput value={sel.deployNumber}
                        onChange={(v) => { const n = typeof v === 'number' ? v : parseInt(String(v)); if (!isNaN(n)) updateChannelSel(idx, { deployNumber: n }); }}
                        min={1} max={999} size="xs" w={58} disabled={!sel.include} styles={{ input: { textAlign: 'center', paddingInline: 4 } }} />
                      <Text size="xs" style={{ flex: 1, minWidth: 0 }} lineClamp={1}>{sel.name}</Text>
                      {hasConflict ? <Badge size="xs" color="red" style={{ flexShrink: 0 }}>conflict</Badge>
                        : <Text size="xs" c="dimmed" style={{ flexShrink: 0, whiteSpace: 'nowrap' }}>{sel.summary}</Text>}
                    </Group>
                  );
                })}
              </Stack>
            </ScrollArea.Autosize>
          </>
        )}
      </Card>

      {probeDone && probeOk && (
        <>
          {conflictNums.size > 0 && (
            <Alert color="red" variant="light" icon={<IconAlertCircle size={16} />}>
              {conflictNums.size} number conflict{conflictNums.size !== 1 ? 's' : ''} with kept channels — renumber the highlighted rows to continue.
            </Alert>
          )}
          <Card withBorder p="lg">
            <Text size="sm" c="dimmed" mb="md">
              Deploying writes to Tunarr now.{setup.fetchArt ? ' Channel art and' : ' '} Plex sync run automatically right after.
            </Text>

            {/* Preview gate */}
            {!cascadeRunning && !previewConfirmed && (
              <>
                {previewLoading && (
                  <Group gap="xs" mb="md">
                    <Loader size="xs" />
                    <Text size="sm" c="dimmed">Calculating diff…</Text>
                  </Group>
                )}
                {previewError && (
                  <Alert color="red" variant="light" icon={<IconAlertCircle size={16} />} mb="md">
                    Could not load preview: {previewError}
                    <Button size="compact-xs" variant="subtle" ml="sm" onClick={loadPreview}>Retry</Button>
                  </Alert>
                )}
                {preview && !previewLoading && (
                  <Stack gap="xs" mb="md">
                    <Text size="sm" fw={600}>What will happen:</Text>
                    {preview.create.length > 0 && (
                      <PreviewBucket label="new (create)" channels={preview.create} color="green" symbol="+" />
                    )}
                    {preview.update.length > 0 && (
                      <PreviewBucket label="changed (update in place)" channels={preview.update} color="blue" symbol="~" />
                    )}
                    {preview.delete.length > 0 && (
                      <PreviewBucket label="removed (delete)" channels={preview.delete} color="red" symbol="−" />
                    )}
                    {preview.unchanged.length > 0 && (
                      <PreviewBucket label="unchanged (left alone)" channels={preview.unchanged} color="dimmed" symbol="=" />
                    )}
                    {preview.foreign.length > 0 && (
                      <PreviewBucket label="not managed by Programmarr (untouched)" channels={preview.foreign} color="dimmed" symbol="·" />
                    )}
                    {preview.create.length === 0 && preview.update.length === 0 && preview.delete.length === 0 && (
                      <Text size="sm" c="dimmed">Nothing to do — lineup is already deployed.</Text>
                    )}
                    <Group gap="sm" mt="xs">
                      <Button color="orange" leftSection={<IconCheck size={15} />}
                        disabled={includedCount === 0 || conflictNums.size > 0}
                        onClick={() => setPreviewConfirmed(true)}>
                        Confirm deploy
                      </Button>
                      <Button variant="subtle" color="gray" onClick={() => { setPreviewConfirmed(false); loadPreview(); }}>Refresh</Button>
                    </Group>
                  </Stack>
                )}
              </>
            )}

            {cascadeRunning && (
              <Stack gap="xs" mb="md">
                <StatusRow status={phase === 'deploying' ? 'running' : 'ok'} label="Deploying to Tunarr" />
                {setup.fetchArt && <StatusRow status={phase === 'art' ? 'running' : phase === 'sync' ? 'ok' : 'pending'} label="Fetching channel art" />}
                <StatusRow status={phase === 'sync' ? 'running' : 'pending'} label="Syncing with Plex" />
                <TerminalOutput
                  lines={phase === 'deploying' ? deployLines : phase === 'art' ? artLines : syncLines}
                  done={false} success height={200} />
              </Stack>
            )}
            {previewConfirmed && !cascadeRunning && (
              <Button color="orange" leftSection={<IconPlayerPlay size={15} />} onClick={runCascade}
                disabled={includedCount === 0 || conflictNums.size > 0}>
                Deploy {includedCount} Channel{includedCount !== 1 ? 's' : ''}
              </Button>
            )}
          </Card>
        </>
      )}
    </Stack>
  );
}

// ── Root ───────────────────────────────────────────────────────────────────────

const blankPlanner: PlannerState = {
  loaded: false, facets: null, activeGenres: {}, activeDecades: {}, selected: {}, curate: {},
};

export default function Run() {
  const [step, setStep] = useState(0);
  const [setup, setSetup] = useState<SetupState>({
    mode: 'edit', method: 'build', includeCollections: false, fetchArt: false, protectedNums: [], start: 1,
  });
  // The one server this run builds and deploys for: read by the Setup step each time it
  // opens, shown there, and sent with every later step. null = not known, so no later step.
  const [server, setServer] = useState<string | null>(null);
  const plannerServer = useRef<string | null>(null);
  const [planner, setPlanner] = useState<PlannerState>(blankPlanner);
  const [aiExtras, setAiExtras] = useState(false);

  const { method, includeCollections } = setup;

  function handleServer(s: string | null) {
    setServer(s);
    if (!s) return;
    if (plannerServer.current && plannerServer.current !== s) setPlanner(blankPlanner);   // picks are per server
    plannerServer.current = s;
  }

  // A re-export may have replaced another server's library: show the Planner the new one.
  function handleExported() {
    if (planner.loaded) api.getFacets().then(f => { if (f.exists) setPlanner(p => ({ ...p, facets: f })); }).catch(() => {});
    next();
  }

  // Called when the user clicks Nuke: clears checked candidates and the AI Extras toggle.
  // genres/decades/comm/autoUpdate are preserved — only selections are reset.
  function handleNuke() {
    setPlanner(p => ({ ...p, selected: {}, curate: {} }));
    setAiExtras(false);
  }

  // Pools the user flagged for AI tonal-splitting (✨ on a broad/decade pick).
  const curatePools = Object.entries(planner.selected)
    .filter(([id]) => planner.curate[id])
    .map(([, spec]) => curatePoolDescription(spec));

  // Build the ordered step list for this method.
  const steps: { key: string; label: string; desc: string }[] = [
    { key: 'setup', label: 'Setup', desc: 'Choose your approach' },
  ];
  if (method !== 'collections') {
    steps.push({ key: 'export', label: 'Export', desc: 'Scan your library' });
    steps.push({ key: 'planner', label: 'Planner', desc: 'Compose your lineup' });
    if (aiExtras) steps.push({ key: 'discover', label: 'AI Extras', desc: 'Discover & curate' });
  }
  if (includeCollections || method === 'collections') {
    steps.push({ key: 'collections', label: 'Collections', desc: 'Choose collections' });
  }
  steps.push({ key: 'deploy', label: 'Deploy', desc: 'Push & sync' });

  const next = () => setStep(s => Math.min(s + 1, steps.length - 1));

  function patchSetup(p: Partial<SetupState>) { setSetup(s => ({ ...s, ...p })); }

  return (
    <Stack gap="lg">
      <Title order={2}>Build Channels</Title>

      <Stepper active={step} onStepClick={(s) => { if (s < step) setStep(s); }} color="orange" size="sm">
        {steps.map(s => (
          <Stepper.Step key={s.key} label={s.label} description={s.desc}>
            <Box mt="lg">
              {s.key === 'setup' && <SetupStep setup={setup} server={server} onServer={handleServer} onChange={patchSetup} onDone={next} onNuke={handleNuke} />}
              {server && s.key === 'export' && <ExportStep server={server} onDone={handleExported} />}
              {server && s.key === 'planner' && <PlannerStep server={server} planner={planner} setPlanner={setPlanner} setup={setup} aiExtras={aiExtras} setAiExtras={setAiExtras} onDone={next} />}
              {server && s.key === 'discover' && <DiscoverStep server={server} discover curatePools={curatePools} onDone={next} />}
              {server && s.key === 'collections' && <CollectionsStep server={server} start={setup.start} onDone={next} />}
              {server && s.key === 'deploy' && <DeployStep server={server} setup={setup} />}
            </Box>
          </Stepper.Step>
        ))}
      </Stepper>
    </Stack>
  );
}
