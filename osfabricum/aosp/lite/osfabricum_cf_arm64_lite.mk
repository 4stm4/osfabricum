$(call inherit-product, device/google/cuttlefish/vsoc_arm64_pgagnostic/phone/aosp_cf.mk)

PRODUCT_NAME := osfabricum_cf_arm64_lite
PRODUCT_MODEL := OSFabricum Cuttlefish ARM64 Lite
PRODUCT_PACKAGES += osfabricum_cuttlefish_lite_config
