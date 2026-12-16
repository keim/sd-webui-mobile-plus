// ファイル情報APIとの通信を行うクラス
export class FileInfoAPI {
    static _imageClass = null;

    static setImageClass(imageClass) {
        this._imageClass = imageClass;
    }

    // 外部URL画像を同一オリジン経由で取得
    static fetchProxyImage(url) {
        return fetch(`api/mobile-plus/proxy-image?url=${encodeURIComponent(url)}`);
    }
}
