import { t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useEffect, useState, type ReactNode } from "react";
import { LoaderCircle } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Callout } from "@/components/ui/callout";
import { useProviderConfig } from "@/hooks/useConfig";
import type { ProviderConfigResponse } from "@/types";
import { SettingGroup } from "./SettingGroup";
import { SettingField } from "./SettingField";
import { SearchProviderEditor } from "./SearchProviderEditor";
import { ProwlarrSettings } from "./ProwlarrSettings";
import { ProviderOrderSettings } from "./ProviderOrderSettings";
import type {
  ReadableConfig,
  SettingsFormData,
  WritableConfig,
} from "../../types/config.generated";
import { CONFIG_MINIMUMS } from "../../types/config.generated";
import { minimumHint } from "@/lib/settingValues";

interface SearchTabProps {
  config: ReadableConfig;
  formData: SettingsFormData;
  onChange: <K extends keyof WritableConfig>(
    key: K,
    value: NonNullable<WritableConfig[K]>,
  ) => void;
  /** Refusals keyed by field, shown under the field. */
  errors?: Record<string, string>;
  onProviderDirtyChange?: (dirty: boolean) => void;
}

const EMPTY_GROUP: ProviderConfigResponse["newznab"] = {
  enabled: false,
  providers: [],
};

function ProviderQueryStatus({
  isLoading,
  error,
  children,
}: {
  isLoading: boolean;
  error: Error | null;
  children: ReactNode;
}) {
  if (isLoading) {
    return (
      <div className="flex items-center gap-2 py-4 text-[12px] text-muted-foreground">
        <LoaderCircle className="h-4 w-4 animate-spin" />{" "}
        <Trans>Loading indexers…</Trans>
      </div>
    );
  }

  if (error) {
    return (
      <div role="alert" className="py-3 text-[12px] text-destructive">
        {error.message}
      </div>
    );
  }

  return children;
}

/**
 * Said above the torrent indexers, whose own switches and Test buttons say
 * nothing about it. The switch belongs to the page form, not to the indexer
 * list, so the notice stays until the page is saved.
 */
function TorrentSearchOff({
  hasClient,
  chosen,
  onTurnOn,
}: {
  hasClient: boolean;
  chosen: boolean;
  onTurnOn: () => void;
}) {
  return (
    <Callout
      tone="warning"
      className="flex flex-wrap items-center justify-between gap-3 px-3 py-2 text-xs"
    >
      <span>
        {chosen
          ? t`Torrent search turns on when you save the changes on this page.`
          : hasClient
            ? t`Torrent search is off, so your torrent indexers are not searched.`
            : t`Torrent search is off. Add a torrent client under Download clients to turn it on.`}
      </span>
      {hasClient && !chosen && (
        <Button type="button" variant="outline" size="sm" onClick={onTurnOn}>
          <Trans>Enable torrent search</Trans>
        </Button>
      )}
    </Callout>
  );
}

function SearchProviderSettings({
  onDirtyChange,
  torrentSearchOff,
}: {
  onDirtyChange?: (dirty: boolean) => void;
  torrentSearchOff: ReactNode;
}) {
  const [newznabDirty, setNewznabDirty] = useState(false);
  const [torznabDirty, setTorznabDirty] = useState(false);
  const [orderDirty, setOrderDirty] = useState(false);
  const dirty = newznabDirty || torznabDirty || orderDirty;
  const providerQuery = useProviderConfig(newznabDirty || torznabDirty);

  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);

  useEffect(() => {
    return () => onDirtyChange?.(false);
  }, [onDirtyChange]);

  const newznab = providerQuery.data?.newznab ?? EMPTY_GROUP;
  const torznab = providerQuery.data?.torznab ?? EMPTY_GROUP;
  // A list that is on screen stays when it cannot be read again.
  const queryError =
    !providerQuery.data && providerQuery.error instanceof Error
      ? providerQuery.error
      : null;

  return (
    <>
      <SettingGroup
        title={t`Usenet indexers`}
        description={t`Configure the Newznab-compatible sources Comicarr searches before handing an NZB to your download client.`}
      >
        <ProviderQueryStatus
          isLoading={providerQuery.isLoading}
          error={queryError}
        >
          {providerQuery.data ? (
            <SearchProviderEditor
              key={`newznab:${JSON.stringify(newznab)}`}
              kind="newznab"
              initial={newznab}
              onDirtyChange={setNewznabDirty}
            />
          ) : null}
        </ProviderQueryStatus>
      </SettingGroup>

      <SettingGroup
        title={t`Torrent indexers`}
        description={t`Configure the Torznab-compatible sources Comicarr searches before handing a torrent to your download client.`}
      >
        {torznab.enabled &&
          torznab.providers.some((provider) => provider.enabled) &&
          torrentSearchOff}
        <ProviderQueryStatus
          isLoading={providerQuery.isLoading}
          error={queryError}
        >
          {providerQuery.data ? (
            <SearchProviderEditor
              key={`torznab:${JSON.stringify(torznab)}`}
              kind="torznab"
              initial={torznab}
              onDirtyChange={setTorznabDirty}
            />
          ) : null}
        </ProviderQueryStatus>
      </SettingGroup>

      <ProviderOrderSettings onDirtyChange={setOrderDirty} />
    </>
  );
}

/** Size limits are stored as text; an empty field stays empty. */
function sizeText(value: number): string {
  return Number.isNaN(value) ? "" : String(value);
}

export function SearchTab({
  config,
  formData,
  onChange,
  errors,
  onProviderDirtyChange,
}: SearchTabProps) {
  const qualityOptions = [
    { value: "0", label: t`Any Quality` },
    { value: "1", label: t`HD Only` },
    { value: "2", label: t`Web-DL Only` },
  ];

  return (
    <div className="space-y-6">
      <ProwlarrSettings
        config={config}
        formData={formData}
        onChange={onChange}
      />

      {/* Where results come from goes first: new users missed the indexer
          list below the pacing knobs (#1505). */}
      <SearchProviderSettings
        onDirtyChange={onProviderDirtyChange}
        torrentSearchOff={
          config.enable_torrent_search ? null : (
            <TorrentSearchOff
              hasClient={Boolean(formData.enable_torrents)}
              chosen={Boolean(formData.enable_torrent_search)}
              onTurnOn={() => onChange("enable_torrent_search", true)}
            />
          )
        }
      />

      <SettingGroup
        title={t`Search pace`}
        description={t`How long Comicarr waits before asking the same indexer again`}
      >
        <SettingField
          label={t`Search delay (seconds)`}
          type="number"
          min={CONFIG_MINIMUMS.search_delay}
          value={formData.search_delay}
          onChange={(value) => onChange("search_delay", value)}
          helpText={`${t`Pause between provider searches during a backlog run. Default 60.`} ${t`At 60, the first few hundred searches of each indexer are only 5 seconds apart; any other value is always kept.`} ${minimumHint("search_delay")}`}
          error={errors?.search_delay}
        />
      </SettingGroup>

      <SettingGroup title={t`Usenet retention`}>
        <SettingField
          label={t`Usenet retention (days)`}
          type="number"
          min={CONFIG_MINIMUMS.usenet_retention}
          value={formData.usenet_retention}
          onChange={(value) => onChange("usenet_retention", value)}
          helpText={t`Usenet results posted longer ago than this are skipped. 0 means no limit, the default. If older comics keep failing to download, enter how many days your Usenet server keeps posts.`}
          error={errors?.usenet_retention}
        />
      </SettingGroup>

      <SettingGroup title={t`RSS check`}>
        <SettingField
          label={t`Enable RSS`}
          type="checkbox"
          checked={formData.enable_rss}
          onChange={(checked) => onChange("enable_rss", checked)}
          helpText={t`Checks the Wanted backlog against your indexers’ new-release feeds, a batch at a time.`}
        />
      </SettingGroup>

      <SettingGroup
        title={t`Quality Settings`}
        description={t`Configure preferred quality for downloads`}
      >
        <SettingField
          label={t`Preferred Quality`}
          value={String(formData.preferred_quality ?? "")}
          type="select"
          options={qualityOptions}
          onChange={(value) => onChange("preferred_quality", Number(value))}
          helpText={t`Filter search results by quality preference`}
        />
      </SettingGroup>

      <SettingGroup
        title={t`File Size Constraints`}
        description={t`Set minimum and maximum file size limits for downloads`}
      >
        <SettingField
          label={t`Enable Minimum Size`}
          type="checkbox"
          checked={formData.use_minsize}
          onChange={(checked) => onChange("use_minsize", checked)}
          helpText={t`Reject downloads smaller than the minimum size`}
        />
        {Boolean(formData.use_minsize) && (
          <SettingField
            label={t`Minimum Size (MB)`}
            value={formData.minsize}
            type="number"
            onChange={(value) => onChange("minsize", sizeText(value))}
            error={errors?.minsize}
            placeholder={t`e.g., 10`}
            helpText={t`Minimum file size in megabytes`}
          />
        )}
        <SettingField
          label={t`Enable Maximum Size`}
          type="checkbox"
          checked={formData.use_maxsize}
          onChange={(checked) => onChange("use_maxsize", checked)}
          helpText={t`Reject downloads larger than the maximum size`}
        />
        {Boolean(formData.use_maxsize) && (
          <SettingField
            label={t`Maximum Size (MB)`}
            value={formData.maxsize}
            type="number"
            onChange={(value) => onChange("maxsize", sizeText(value))}
            error={errors?.maxsize}
            placeholder={t`e.g., 500`}
            helpText={t`Maximum file size in megabytes`}
          />
        )}
      </SettingGroup>
    </div>
  );
}
