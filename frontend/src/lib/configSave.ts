import type {
  ReadableConfig,
  SettingsFormData,
  WritableConfig,
} from "../types/config.generated";

const REDACTED_SECRET_FIELDS: ReadonlyArray<{
  field: keyof WritableConfig;
  indicator: keyof ReadableConfig;
}> = [
  { field: "ai_api_key", indicator: "ai_api_key_set" },
  { field: "comicvine_api", indicator: "comicvine_api_set" },
  { field: "mal_client_id", indicator: "mal_client_id_set" },
  { field: "pixeldrain_api_key", indicator: "pixeldrain_api_key_set" },
  { field: "metron_password", indicator: "metron_password_set" },
  { field: "prowl_keys", indicator: "prowl_keys_set" },
  { field: "slack_webhook_url", indicator: "slack_webhook_url_set" },
  { field: "mattermost_webhook_url", indicator: "mattermost_webhook_url_set" },
  { field: "discord_webhook_url", indicator: "discord_webhook_url_set" },
  { field: "sab_apikey", indicator: "sab_apikey_set" },
  { field: "nzbget_password", indicator: "nzbget_password_set" },
  { field: "qbittorrent_password", indicator: "qbittorrent_password_set" },
  { field: "deluge_password", indicator: "deluge_password_set" },
  { field: "transmission_password", indicator: "transmission_password_set" },
];

/** What a save sends. `original` is the form as it was last loaded or saved. */
export function prepareConfigSaveData(
  formData: SettingsFormData & { api_key?: string },
  config?: ReadableConfig,
  original: SettingsFormData = config ?? {},
): SettingsFormData {
  const { api_key: _api_key, ...saveData } = formData;

  for (const { field, indicator } of REDACTED_SECRET_FIELDS) {
    if (!saveData[field] && config?.[indicator]) {
      delete saveData[field];
    }
  }

  const saved = original as Record<string, unknown>;
  const pending = saveData as Record<string, unknown>;
  const isEdit = (field: string) => pending[field] !== saved[field];
  for (const field of Object.keys(pending)) {
    // A secret saved earlier on this page is still in the form, as the server
    // never returns it. A new address of its server needs it again.
    const host = `${field.split("_")[0]}_host`;
    const goesWithHost =
      !(field in (config ?? {})) && host in pending && isEdit(host);
    if (!isEdit(field) && !goesWithHost) delete pending[field];
  }

  return saveData;
}

/**
 * The form after the settings were read again. Another device or tab can save
 * too, so a field that was not edited here takes the server's value. Otherwise
 * the next save would send the old one back.
 */
export function withServerValues(
  form: SettingsFormData,
  original: SettingsFormData,
  config: ReadableConfig,
): SettingsFormData {
  const edited = form as Record<string, unknown>;
  const before = original as Record<string, unknown>;
  const edits = Object.keys(edited).filter(
    (field) => edited[field] !== before[field],
  );
  return {
    ...form,
    ...config,
    ...Object.fromEntries(edits.map((field) => [field, edited[field]])),
  };
}
