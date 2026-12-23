// Gathers the trust evidence for one check-in / heartbeat from a position fix.
import { fetchIntegrityNonce } from "./attendanceApi";
import { collectDeviceEvidence } from "./deviceIntegrity";
import { buildLocationEvidence, buildTrustPayload, PositionLike, TrustPayload } from "./trust";
import { Platform } from "react-native";

/** `integrity`: add a Play Integrity token (check-in only). No position: device evidence only. */
export async function collectTrust(position: PositionLike | null, integrity = false): Promise<TrustPayload> {
  const device = await collectDeviceEvidence(integrity ? fetchIntegrityNonce : undefined);
  return position ? buildTrustPayload(buildLocationEvidence(position, Platform.OS), device) : { device };
}
