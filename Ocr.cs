using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;
using System.Threading;
using Windows.Foundation;
using Windows.Globalization;
using Windows.Graphics.Imaging;
using Windows.Media.Ocr;
using Windows.Storage.Streams;

internal static class Program
{
    private static void Main()
    {
        Console.OutputEncoding = new UTF8Encoding(false);
        var engine = OcrEngine.TryCreateFromLanguage(new Language("zh-Hans-CN"));
        if (engine == null) throw new InvalidOperationException("Chinese OCR unavailable");
        using (var input = new BinaryReader(Console.OpenStandardInput()))
        {
            while (true)
            {
                int width;
                try { width = input.ReadInt32(); }
                catch (EndOfStreamException) { break; }
                int height = input.ReadInt32();
                byte[] pixels = input.ReadBytes(width * height);
                using (var writer = new DataWriter())
                {
                    writer.WriteBytes(pixels);
                    var buffer = writer.DetachBuffer();
                    using (var bitmap = SoftwareBitmap.CreateCopyFromBuffer(buffer, BitmapPixelFormat.Gray8, width, height))
                    {
                        var operation = engine.RecognizeAsync(bitmap);
                        while (operation.Status == AsyncStatus.Started) Thread.Sleep(1);
                        var result = operation.GetResults();
                        var lines = new List<string>();
                        foreach (var line in result.Lines)
                        {
                            double x0 = width, y0 = height, x1 = 0, y1 = 0;
                            foreach (var word in line.Words)
                            {
                                var rect = word.BoundingRect;
                                x0 = Math.Min(x0, rect.Left);
                                y0 = Math.Min(y0, rect.Top);
                                x1 = Math.Max(x1, rect.Right);
                                y1 = Math.Max(y1, rect.Bottom);
                            }
                            lines.Add(string.Format(CultureInfo.InvariantCulture, "{0:F0},{1:F0},{2:F0},{3:F0}:{4}", x0, y0, x1, y1, line.Text));
                        }
                        Console.WriteLine(string.Join("\t", lines));
                    }
                }
            }
        }
    }
}
