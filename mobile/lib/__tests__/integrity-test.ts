jest.mock("react-native", () => ({ Platform: { OS: "android" } }));
jest.mock("expo-constants", () => ({
  expoConfig: { version: "1.0.0", extra: { playIntegrityCloudProjectNumber: "123" } },
}));
jest.mock("jail-monkey", () => ({ isJailBroken: () => false }));
let mockTokenCount = 0;
jest.mock("@expo/app-integrity", () => ({
  prepareIntegrityTokenProviderAsync: jest.fn(async () => {}),
  requestIntegrityCheckAsync: jest.fn(async (hash: string) => `token-${++mockTokenCount}-for-${hash}`),
}));

import { collectDeviceEvidence } from "../deviceIntegrity";

describe("Play Integrity evidence", () => {
  it("requests a new nonce and token for every check-in and sends both", async () => {
    let n = 0;
    const getNonce = jest.fn(async () => `nonce-${++n}`);
    const first = await collectDeviceEvidence(getNonce);
    const second = await collectDeviceEvidence(getNonce);
    expect(first).toMatchObject({ integrity_nonce: "nonce-1", integrity_token: "token-1-for-nonce-1" });
    expect(second).toMatchObject({ integrity_nonce: "nonce-2", integrity_token: "token-2-for-nonce-2" });
  });

  it("sends no token or nonce when none is asked for (heartbeats)", async () => {
    const device = await collectDeviceEvidence();
    expect(device).not.toHaveProperty("integrity_token");
    expect(device).not.toHaveProperty("integrity_nonce");
  });
});
