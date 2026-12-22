import { SectionHeader } from "@/components/ui/section-header";

interface SettingGroupProps {
  title: string;
  description?: string;
  children: React.ReactNode;
}

export function SettingGroup({
  title,
  description,
  children,
}: SettingGroupProps) {
  return (
    <section className="mb-8">
      <SectionHeader title={title} description={description} className="mb-4" />
      <div className="space-y-2">{children}</div>
    </section>
  );
}
