"use client";

import dynamic from "next/dynamic";

const NightScene = dynamic(() => import("./NightScene"), { ssr: false });

export function SceneLoader() {
  return <NightScene />;
}
