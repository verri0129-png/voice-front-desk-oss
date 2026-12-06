// swift-tools-version:5.9
import PackageDescription

let package = Package(
    name: "Counter",
    platforms: [.macOS(.v14)],
    targets: [
        // 不碰音訊／介面的純邏輯：協定解析、ep 閘門、插話偵測、燈號、對話紀錄與捲動。
        .target(name: "CounterCore", path: "Sources/CounterCore"),
        .executableTarget(name: "Counter", dependencies: ["CounterCore"], path: "Sources/Counter"),
        // 只有 Command Line Tools（沒裝 Xcode）時 XCTest／Swift Testing 都找不到，
        // 所以檢查寫成一般執行檔：`swift run CoreChecks`，失敗時結束碼非 0。
        .executableTarget(name: "CoreChecks", dependencies: ["CounterCore"], path: "Sources/CoreChecks"),
    ]
)
