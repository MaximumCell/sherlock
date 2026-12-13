import type { Metadata } from "next";
import { CamerasView } from "@/components/cameras/cameras-view";

export const metadata: Metadata = {
  title: "Live cameras",
  description: "Public webcams and street-level images near any town, area or landmark.",
};

export default function CamerasPage() {
  return <CamerasView />;
}
