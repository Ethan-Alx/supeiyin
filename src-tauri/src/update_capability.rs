use serde::Serialize;

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct UpdateCapability {
    pub(crate) enabled: bool,
    pub(crate) reason: Option<String>,
}

pub(crate) fn configured_update_capability(config: &serde_json::Value) -> UpdateCapability {
    let updater = config.pointer("/plugins/updater");
    let endpoints_available = updater
        .and_then(|value| value.get("endpoints"))
        .and_then(serde_json::Value::as_array)
        .is_some_and(|endpoints| {
            endpoints.iter().any(|endpoint| {
                endpoint
                    .as_str()
                    .is_some_and(|value| !value.trim().is_empty())
            })
        });
    let pubkey_available = updater
        .and_then(|value| value.get("pubkey"))
        .and_then(serde_json::Value::as_str)
        .is_some_and(|value| !value.trim().is_empty());

    if endpoints_available && pubkey_available {
        return UpdateCapability {
            enabled: true,
            reason: None,
        };
    }
    UpdateCapability {
        enabled: false,
        reason: Some("内部版由管理员手动分发安装包".to_string()),
    }
}

pub(crate) fn current_update_capability() -> UpdateCapability {
    let config =
        serde_json::from_str(include_str!("../tauri.conf.json")).unwrap_or(serde_json::Value::Null);
    configured_update_capability(&config)
}

#[cfg(test)]
mod tests {
    use super::{configured_update_capability, current_update_capability};

    #[test]
    fn internal_empty_updater_contract_is_explicitly_disabled() {
        let capability = current_update_capability();
        assert!(!capability.enabled);
        assert_eq!(
            capability.reason.as_deref(),
            Some("内部版由管理员手动分发安装包")
        );
    }

    #[test]
    fn configured_signed_endpoint_enables_updates() {
        let config = serde_json::json!({
            "plugins": {
                "updater": {
                    "endpoints": ["https://updates.example.test/latest.json"],
                    "pubkey": "trusted-public-key"
                }
            }
        });
        let capability = configured_update_capability(&config);
        assert!(capability.enabled);
        assert!(capability.reason.is_none());
    }
}
