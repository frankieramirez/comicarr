import { t } from "@lingui/core/macro";
import { SettingGroup } from "./SettingGroup";
import { SettingField } from "./SettingField";
import { serverUrl } from "@/lib/serverUrl";
import type {
  ReadableConfig,
  SettingsFormData,
  WritableConfig,
} from "../../types/config.generated";

interface GeneralTabProps {
  config: ReadableConfig;
  formData: SettingsFormData;
  onChange: <K extends keyof WritableConfig>(
    key: K,
    value: NonNullable<WritableConfig[K]>,
  ) => void;
}

export function GeneralTab({ config, formData, onChange }: GeneralTabProps) {
  const comicvineEnabled = formData.comicvine_enabled ?? true;
  const mangadexEnabled = formData.mangadex_enabled ?? false;

  return (
    <div className="space-y-6">
      <SettingGroup
        title={t`Content Sources`}
        description={t`Choose which content sources to enable. At least one must be active.`}
      >
        <SettingField
          label={t`Comics (Comic Vine)`}
          type="checkbox"
          checked={comicvineEnabled}
          onChange={(checked) => onChange("comicvine_enabled", checked)}
          helpText={t`Enable comic search and metadata from Comic Vine`}
        />
        <SettingField
          label={t`Manga (MangaDex)`}
          type="checkbox"
          checked={mangadexEnabled}
          onChange={(checked) => onChange("mangadex_enabled", checked)}
          helpText={t`Enable manga search and metadata from MangaDex`}
        />
      </SettingGroup>

      <SettingGroup
        title={t`Reading apps (OPDS)`}
        description={t`Read your library in an app such as Panels, Chunky or KOReader. Changes apply as soon as you save.`}
      >
        <SettingField
          label={t`Enable OPDS catalog`}
          type="checkbox"
          checked={formData.opds_enable ?? false}
          onChange={(checked) => onChange("opds_enable", checked)}
          helpText={t`Anyone who signs in to the catalog can browse and download everything in your library. While this is off, the catalog does not exist.`}
        />
        <SettingField
          label={t`Catalog address`}
          value={`${serverUrl(window.location.origin, config.http_root)}/opds/`}
          type="text"
          readOnly
          helpText={t`Add this address in the app. Sign in with your Comicarr username and password, or with the ones set for OPDS in config.ini. If the address says localhost, use the server's name or IP address instead.`}
        />
      </SettingGroup>

      <SettingGroup
        title={t`Server folders`}
        description={t`Set in config.ini and read-only here. Library and import folders are under Folders and naming.`}
      >
        <SettingField
          label={t`Cache Directory`}
          value={config.cache_dir}
          type="text"
          readOnly
          helpText={t`Location for cached data and thumbnails`}
        />
        <SettingField
          label={t`Log Directory`}
          value={config.log_dir}
          type="text"
          readOnly
          helpText={t`Location for application logs`}
        />
      </SettingGroup>
    </div>
  );
}
