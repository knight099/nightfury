"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { Btn, Pill } from "@/components/v2/ui";

/** Owner switch for cross-camera re-identification. */
export function ReidSettingCard() {
  const qc = useQueryClient();
  const { data, error } = useQuery({ queryKey: ["reid-setting"], queryFn: () => api.getReidSetting() });
  const save = useMutation({
    mutationFn: (enabled: boolean) => api.setReidSetting(enabled),
    onSuccess: (d) => qc.setQueryData(["reid-setting"], d),
  });
  if (error) return null;
  const on = !!data?.enabled;

  return (
    <section className="nw-panel p-6 mt-4">
      <div className="flex items-center justify-between gap-4">
        <div className="text-base font-bold">Cross-camera re-identification</div>
        {data && <Pill tone={on ? "green" : "neutral"}>{on ? "On" : "Off"}</Pill>}
      </div>
      <p className="text-sm text-[oklch(75%_0.01_265)] mt-2 max-w-2xl">
        Edge boxes describe what each person in an event is wearing, so an event can show similar-looking
        people seen on other cameras at the same site. No faces are used. Descriptions are kept as long as
        their events; turning this off deletes them all.
      </p>
      {data?.caveat && <p className="text-xs text-[oklch(55%_0.01_265)] mt-2 max-w-2xl">{data.caveat}</p>}
      {save.isError && (
        <p role="alert" className="text-sm text-[oklch(70.4%_0.191_22.216)] mt-3">
          {save.error instanceof Error ? save.error.message : "Could not save."}
        </p>
      )}
      <Btn
        className="mt-4"
        variant={on ? "danger" : "primary"}
        disabled={!data || save.isPending}
        onClick={() => {
          if (on && !window.confirm("Turn off and delete every stored appearance description?")) return;
          save.mutate(!on);
        }}
      >
        {on ? "Turn off and delete descriptions" : "Turn on"}
      </Btn>
    </section>
  );
}
