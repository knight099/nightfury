"use client";

import { Suspense } from "react";
import { useSearchParams } from "next/navigation";
import CameraMapV2 from "@/components/v2/CameraMapV2";

// V2-styled rendering of the same data/logic as the V1 page
// (components/map/CameraMap.tsx). ?event=<id> draws that event's journey.
function MapWithParams() {
  const eventId = useSearchParams().get("event");
  return <CameraMapV2 eventId={eventId} />;
}

export default function MapPageV2() {
  return (
    <Suspense fallback={null}>
      <MapWithParams />
    </Suspense>
  );
}
