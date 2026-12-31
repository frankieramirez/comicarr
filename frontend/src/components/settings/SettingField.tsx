import { t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useId, type ReactNode } from "react";
import { Check } from "lucide-react";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { typedInteger } from "@/lib/settingValues";
import { cn } from "@/lib/utils";

interface SelectOption {
  value: string | number;
  label: string;
}

/** Label for a coded select value. Used so the trigger does not wait for the popup to mount. */
export function labelForSelectValue(
  options: SelectOption[],
  value?: string | number,
): string | undefined {
  if (value === undefined || value === null) return undefined;
  const wanted = value.toString();
  return options.find((option) => option.value.toString() === wanted)?.label;
}

interface BaseProps {
  label: string;
  helpText?: ReactNode;
  error?: string;
  disabled?: boolean;
}

interface LayoutProps {
  readOnly?: false;
  placeholder?: string;
  /** Drop the row padding, for fields laid out in a grid inside a card. */
  dense?: boolean;
  /** Monospace, for hosts, paths and other machine values. */
  mono?: boolean;
  className?: string;
}

interface TextProps extends BaseProps, LayoutProps {
  type?: "text" | "password" | "textarea";
  value: string | undefined;
  onChange: (value: string) => void;
}

interface NumberProps extends BaseProps, LayoutProps {
  type: "number";
  value: string | number | undefined;
  /**
   * Gets a whole number, or NaN while the field is empty or unreadable. Saving
   * refuses NaN (`settingValueErrors`), so never swap in a default here.
   */
  onChange: (value: number) => void;
  /** Minimum accepted value. */
  min?: number;
}

interface CheckboxProps extends BaseProps {
  type: "checkbox";
  checked: boolean | undefined;
  onChange: (checked: boolean) => void;
}

interface SelectProps extends BaseProps, LayoutProps {
  type: "select";
  value: string | number | undefined;
  options: SelectOption[];
  onChange: (value: string) => void;
}

interface ReadOnlyProps {
  label: string;
  helpText?: ReactNode;
  type?: "text" | "number";
  value: string | number | undefined;
  readOnly: true;
}

/**
 * One labelled setting. `type` decides what `onChange` hands back, so a
 * checkbox cannot be wired to a text setting and no caller needs a cast.
 */
export type SettingFieldProps =
  TextProps | NumberProps | CheckboxProps | SelectProps | ReadOnlyProps;

export function SettingField(props: SettingFieldProps) {
  if (props.type === "checkbox") return <CheckboxSetting {...props} />;
  if (props.readOnly) return <ReadOnlySetting {...props} />;
  return <InputSetting {...props} />;
}

function useFieldIds(helpText?: ReactNode, error?: string) {
  const fieldId = useId();
  const helpId = `${fieldId}-help`;
  const errorId = `${fieldId}-error`;
  const describedBy =
    [helpText ? helpId : null, error ? errorId : null]
      .filter(Boolean)
      .join(" ") || undefined;
  return { fieldId, helpId, errorId, describedBy };
}

function testIdFor(label: string): string {
  return `field-${label.toLowerCase().replace(/\s+/g, "-")}`;
}

function CheckboxSetting({
  label,
  helpText,
  error,
  disabled = false,
  checked,
  onChange,
}: CheckboxProps) {
  const { fieldId, helpId, errorId, describedBy } = useFieldIds(
    helpText,
    error,
  );
  return (
    <label
      htmlFor={fieldId}
      className={cn(
        // relative keeps the hidden input in its row. Without it the input makes
        // the whole page taller, and focusing it scrolls there.
        "relative flex items-start gap-3 py-2.5 px-3 rounded-lg border-[0.5px] border-border bg-card select-none",
        disabled ? "cursor-not-allowed opacity-60" : "cursor-pointer",
      )}
    >
      <input
        id={fieldId}
        data-testid={testIdFor(label)}
        type="checkbox"
        checked={!!checked}
        onChange={(event) => onChange(event.target.checked)}
        disabled={disabled}
        aria-describedby={describedBy}
        className="sr-only peer"
      />
      <span
        className={cn(
          "mt-0.5 shrink-0 w-4 h-4 rounded-[3px] grid place-items-center border peer-focus-visible:ring-2 peer-focus-visible:ring-ring peer-focus-visible:ring-offset-2 peer-focus-visible:ring-offset-background",
          checked ? "border-primary bg-primary" : "border-border",
        )}
      >
        {checked && (
          <Check className="w-3 h-3 text-primary-foreground" strokeWidth={3} />
        )}
      </span>
      <span className="flex-1 min-w-0">
        <span className="block text-[13px] font-medium">{label}</span>
        {helpText && (
          <span
            id={helpId}
            className="block text-xs text-muted-foreground mt-0.5"
          >
            {helpText}
          </span>
        )}
        {error && (
          <span id={errorId} className="block text-xs text-destructive mt-0.5">
            {error}
          </span>
        )}
      </span>
    </label>
  );
}

function ReadOnlySetting({ label, helpText, value }: ReadOnlyProps) {
  return (
    <div className="grid gap-2 sm:gap-4 py-3 sm:items-center grid-cols-1 sm:[grid-template-columns:200px_1fr]">
      <div>
        <div className="text-sm font-medium">{label}</div>
        {helpText && (
          <div className="text-xs text-muted-foreground mt-0.5 leading-snug">
            {helpText}
          </div>
        )}
      </div>
      <div className="flex items-center gap-2 min-w-0">
        <div className="flex-1 min-w-0 font-mono text-[12px] px-3 py-1.5 rounded-control border bg-card break-all">
          {/* An address or a path keeps its order in a right-to-left language. */}
          <bdi dir="ltr">{value ?? "—"}</bdi>
        </div>
        <span className="font-mono text-[10px] text-muted-foreground shrink-0">
          <Trans>read-only</Trans>
        </span>
      </div>
    </div>
  );
}

type InputSettingProps = TextProps | NumberProps | SelectProps;

function InputSetting(props: InputSettingProps) {
  const { label, helpText, error, dense = false, className } = props;
  const { fieldId, helpId, errorId, describedBy } = useFieldIds(
    helpText,
    error,
  );
  return (
    <div className={cn("min-w-0", !dense && "py-2.5", className)}>
      <Label htmlFor={fieldId} className="text-[13px] font-medium">
        {label}
      </Label>
      <div className="mt-1.5">
        <SettingControl
          {...props}
          id={fieldId}
          describedBy={describedBy}
          testId={testIdFor(label)}
        />
      </div>
      {helpText && (
        <p id={helpId} className="text-[11px] text-muted-foreground mt-1">
          {helpText}
        </p>
      )}
      {error && (
        <p id={errorId} className="text-[11px] text-destructive mt-1">
          {error}
        </p>
      )}
    </div>
  );
}

function SettingControl(
  props: InputSettingProps & {
    id: string;
    describedBy: string | undefined;
    testId: string;
  },
) {
  const { id, describedBy, testId, placeholder, disabled, error, mono } = props;
  const shared = {
    id,
    "data-testid": testId,
    "aria-describedby": describedBy,
    "aria-invalid": error ? (true as const) : undefined,
  };

  if (props.type === "select") {
    return (
      <Select
        value={props.value?.toString()}
        onValueChange={(next) => {
          if (typeof next === "string") props.onChange(next);
        }}
        disabled={disabled}
      >
        <SelectTrigger {...shared}>
          <SelectValue placeholder={placeholder ?? t`Select…`}>
            {labelForSelectValue(props.options, props.value)}
          </SelectValue>
        </SelectTrigger>
        <SelectContent>
          {props.options.map((option) => (
            <SelectItem key={option.value} value={option.value.toString()}>
              {option.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    );
  }

  if (props.type === "textarea") {
    return (
      <Textarea
        {...shared}
        value={props.value ?? ""}
        onChange={(event) => props.onChange(event.target.value)}
        placeholder={placeholder}
        rows={3}
        disabled={disabled}
        className="font-mono"
      />
    );
  }

  if (props.type === "number") {
    return (
      <Input
        {...shared}
        type="number"
        value={Number.isNaN(props.value) ? "" : (props.value ?? "")}
        onChange={(event) => props.onChange(typedInteger(event.target.value))}
        placeholder={placeholder}
        min={props.min}
        disabled={disabled}
        className={mono ? "font-mono" : undefined}
      />
    );
  }

  return (
    <Input
      {...shared}
      type={props.type ?? "text"}
      value={props.value ?? ""}
      onChange={(event) => props.onChange(event.target.value)}
      placeholder={placeholder}
      disabled={disabled}
      // A server's API key is not a site login: keep browsers from filling a
      // saved Comicarr password into it.
      autoComplete={props.type === "password" ? "new-password" : "off"}
      className={mono ? "font-mono" : undefined}
    />
  );
}
