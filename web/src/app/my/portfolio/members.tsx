"use client";

import { useQuery } from "@tanstack/react-query";
import { Select } from "@/components/ui";
import { api } from "@/lib/api";
import { useMe } from "@/lib/session";

type Member = { id: number; name: string; is_family_head: boolean };
type Profile = { id: number; name: string; family: string | null; is_family_head: boolean; family_members: Member[] };

/** The signed-in investor and, for a family head, the family they may look at. */
export function useFamily() {
  const { data: me } = useMe();
  const { data: profile } = useQuery({
    queryKey: ["clients", me?.client_id],
    queryFn: () => api.get<Profile>(`/clients/${me!.client_id}`),
    enabled: !!me?.client_id,
    staleTime: 5 * 60_000,
  });
  const self = profile ? [{ id: profile.id, name: profile.name, is_family_head: profile.is_family_head }] : [];
  // only a family head may open the other members' accounts
  const members = profile?.is_family_head && profile.family_members.length ? profile.family_members : self;
  return { me, profile, members };
}

/** "Whole family" or one member; hidden when there is nobody to switch to. `value` null = everyone. */
export function MemberSwitch({ members, value, onChange }: { members: Member[]; value: number | null; onChange: (id: number | null) => void }) {
  if (members.length < 2) return null;
  return (
    <Select
      aria-label="Family member"
      className="w-56"
      value={value ?? ""}
      onChange={(e) => onChange(e.target.value ? Number(e.target.value) : null)}
      options={[{ value: "", label: "Whole family" }, ...members.map((m) => ({ value: m.id, label: m.name }))]}
    />
  );
}
