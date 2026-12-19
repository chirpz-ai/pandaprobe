"use client";

import { useProject } from "@/components/providers/ProjectProvider";
import { useOrgId } from "@/hooks/useNavigation";
import { Miner } from "@/components/features/miner/Miner";
import "@/components/features/miner/miner.css";

export default function MinerPage() {
  const { currentProject } = useProject();
  const org = useOrgId();
  if (!currentProject || currentProject.org_id !== org)
    return (
      <div role="status" className="text-xs text-text-dim">
        Resolving project…
      </div>
    );
  return (
    <Miner
      key={org + "/" + currentProject.id}
      org={org}
      project={currentProject.id}
      name={currentProject.name}
    />
  );
}
