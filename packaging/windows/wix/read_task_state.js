// The previous MSI removes the task during RemoveExistingProducts.
// Carry the pause decision only in this install session, never in agent.toml.
var service = new ActiveXObject("Schedule.Service");
service.Connect();
var folder = service.GetFolder("\\");
var suffix = Session.Property("AgentProfile") === "development" ? "-Development" : "";
var name = "CodexRemoteAgent" + suffix + "-" + Session.Property("UserSID");
try {
    if (!folder.GetTask(name).Enabled) {
        Session.Property("AgentTaskPaused") = "yes";
    }
} catch (error) {
    // A missing task can be repaired. Other errors must not silently resume it.
    if ((error.number >>> 0) !== 0x80070002) {
        throw error;
    }
}
