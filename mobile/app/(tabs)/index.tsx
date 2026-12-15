import Timer from "@/components/timer";

import React, { useContext } from "react";
import { Alert, StyleSheet, Text, TouchableOpacity, View } from "react-native";
import { AppContext } from "@/context/AppContext";
import FaceRecognition from "@/components/face_recog";
import PermissionGate from "@/components/PermissionGate";

export default function App() {
  const {
    isInsideGeofence,
    isFaceScanned,
    isCheckedIn,
    wfhEnabled,
    remoteRequested,
    setRemoteRequested,
    checkOut,
    checkInHeld,
    resumeCheckIn,
  } = useContext(AppContext);

  // Ask for a face scan only when it's needed to check in (at the office, or for a remote day).
  const needsFace = !isCheckedIn && !isFaceScanned && (isInsideGeofence || remoteRequested);
  const canOfferRemote = wfhEnabled && !isCheckedIn && !isInsideGeofence && !remoteRequested;
  // After checking out at the office, the app waits to be asked before checking in again.
  const canCheckInAgain = checkInHeld && !isCheckedIn && isInsideGeofence && isFaceScanned && !remoteRequested;

  const confirmCheckOut = () =>
    Alert.alert("Check out", "End your work session now?", [
      { text: "Cancel", style: "cancel" },
      { text: "Check out", style: "destructive", onPress: () => checkOut() },
    ]);

  return (
    <PermissionGate>
      {needsFace ? <FaceRecognition /> : <Timer />}
      {remoteRequested && !isCheckedIn && (
        <TouchableOpacity style={styles.link} onPress={() => setRemoteRequested(false)}>
          <Text style={styles.linkText}>Cancel working from home</Text>
        </TouchableOpacity>
      )}
      {isCheckedIn && (
        <View style={styles.remote}>
          <TouchableOpacity style={styles.button} onPress={confirmCheckOut}>
            <Text style={styles.buttonText}>Check out</Text>
          </TouchableOpacity>
        </View>
      )}
      {canCheckInAgain && (
        <View style={styles.remote}>
          <TouchableOpacity style={styles.button} onPress={resumeCheckIn}>
            <Text style={styles.buttonText}>Check in again</Text>
          </TouchableOpacity>
        </View>
      )}
      {canOfferRemote && (
        <View style={styles.remote}>
          <TouchableOpacity style={styles.button} onPress={() => setRemoteRequested(true)}>
            <Text style={styles.buttonText}>Work from home today</Text>
          </TouchableOpacity>
        </View>
      )}
    </PermissionGate>
  );
}

const styles = StyleSheet.create({
  remote: { position: "absolute", bottom: 24, left: 0, right: 0, alignItems: "center" },
  button: { backgroundColor: "#442c91", paddingVertical: 12, paddingHorizontal: 28, borderRadius: 8 },
  buttonText: { color: "#fff", fontWeight: "bold", fontSize: 16 },
  link: { alignItems: "center", padding: 12 },
  linkText: { color: "#6A4CAF", fontSize: 16, textDecorationLine: "underline" },
});
