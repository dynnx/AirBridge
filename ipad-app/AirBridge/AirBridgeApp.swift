import SwiftUI

@main
struct AirBridgeApp: App {
    @StateObject private var model = AppModel()
    @Environment(\.scenePhase) private var phase

    var body: some Scene {
        WindowGroup {
            RootView()
                .environmentObject(model)
        }
        .onChange(of: phase) { newPhase in
            // iPadOS closes a suspended app's sockets, so everything is opened afresh each time
            switch newPhase {
            case .active: model.activate()
            case .background: model.deactivate()
            default: break
            }
        }
    }
}
